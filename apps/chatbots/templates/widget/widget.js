// ==========================================================
// File: apps/chatbots/templates/widget/widget.js
// Purpose: Main widget loader script with real-time config updates
// ==========================================================

(function () {
  'use strict';

  const previousKylo = window.kylo;
  const queuedCalls =
    previousKylo && previousKylo.q ? previousKylo.q.slice() : [];

  const API_BASE_URL = '{{ api_base_url }}';
  const WS_PROTOCOL = '{{ ws_protocol }}';
  const HOST = '{{ host }}';
  const IFRAME_BASE_URL = API_BASE_URL + 'chatbots/widget/';

  const KyloWidget = {
    config: {},
    token: null,
    iframe: null,
    button: null,
    buttonIcon: null,
    bubble: null,         // proactive pop bubble
    badge: null,          // unread dot on button
    isOpen: false,
    isExpanded: false,
    conversationId: null,
    sessionId: null,

    init: function (config) {
      if (!config || !config.token) {
        console.error('Kylo Widget: token is required');
        return;
      }

      this.token = config.token;
      // Ephemeral preview mode — forwarded to the inner chat iframe so its
      // test messages are generated but never stored.
      this.preview = !!config.preview;
      this.previewToken = config.previewToken || null;
      this.sessionId = this.getOrCreateSessionId();

      this.fetchConfig()
        .then(() => {
          this.createWidget();
          this.setupMessageListener();
          this.setupHostThemeSync();
        })
        .catch(err => {
          // Widget unavailable — the chatbot doesn't exist, is disabled, was
          // deleted, or the embed token is wrong. Render NOTHING (no launcher,
          // no error card) so visitors never see a broken widget. Surface a
          // clear console error instead so the site's developers can fix it.
          console.error(
            '[Kylo Widget] Not rendered: this chatbot does not exist or has ' +
            'been disabled. Verify the agent is live and the embed token in your ' +
            'snippet is correct. (Error code: WIDGET_UNAVAILABLE)',
            err
          );
        });
    },

    open: function () {
      if (!this.isOpen) this.toggle();
    },

    close: function () {
      if (this.isOpen) this.toggle();
    },

    fetchConfig: async function () {
      const url = `${API_BASE_URL}chatbots/widget/${this.token}/config/`;
      const res = await fetch(url);
      const data = await res.json();

      if (!data.success) {
        throw new Error(data.error || 'Unknown config error');
      }

      // ✅ CRITICAL FIX: Map button_color to secondary_color for backwards compatibility
      const config = data.config || {};
      if (config.button_color && !config.secondary_color) {
        config.secondary_color = config.button_color;
        delete config.button_color;
      }

      // The agent's display name + avatar come back at the TOP level of the
      // response, not inside `config`. Map them in so the proactive bubble shows
      // the real agent — otherwise it always falls back to "Assistant"/"A".
      if (!config.bot_name && data.chatbot_name) config.bot_name = data.chatbot_name;
      if (!config.bot_avatar && data.avatar && data.avatar.url) config.bot_avatar = data.avatar.url;

      this.config = config;
      console.log('✅ Loaded widget config:', this.config);
    },

    getOrCreateSessionId: function () {
      let sessionId = null;

      try {
        sessionId = localStorage.getItem('kylo_session_id');
      } catch (e) { }

      if (!sessionId) {
        sessionId =
          'session_' +
          Date.now() +
          '_' +
          Math.random().toString(36).substr(2, 9);

        try {
          localStorage.setItem('kylo_session_id', sessionId);
        } catch (e) { }
      }

      return sessionId;
    },

    createWidget: function () {
      if (!document.body) {
        document.addEventListener('DOMContentLoaded', () => {
          this.createButton();
          this.createBadge();
          this.createIframe();
          this.attachEventListeners();
          this.scheduleProactiveBubble();
        });
      } else {
        this.createButton();
        this.createBadge();
        this.createIframe();
        this.attachEventListeners();
        this.scheduleProactiveBubble();
      }
    },

    createIframe: function () {
      const iframe = document.createElement('iframe');
      iframe.id = 'kylo-chatbot-iframe';
      iframe.title = 'Kylo AI Chatbot';
      // Cache-bust per page load so a stale iframe document is never reused.
      const cb = 'cb=' + Date.now();
      const previewQs = this.preview
        ? `preview=1${this.previewToken ? `&pt=${encodeURIComponent(this.previewToken)}` : ''}&`
        : '';
      iframe.src = `${IFRAME_BASE_URL}${this.token}/?${previewQs}${cb}`;
      iframe.style.cssText = this.getIframeStyles();

      document.body.appendChild(iframe);
      this.iframe = iframe;
    },

    getIframeStyles: function () {
      const position = this.config.position || 'bottom-right';
      const isBottom = position.includes('bottom');
      const isRight = position.includes('right');

      return `
        position: fixed;
        ${isBottom ? 'bottom: 90px;' : 'top: 90px;'}
        ${isRight ? 'right: 20px;' : 'left: 20px;'}
        width: 400px;
        height: 600px;
        max-height: calc(100vh - 120px);
        border: none;
        border-radius: 16px;
        box-shadow: 0 12px 40px rgba(15,23,42,0.22);
        z-index: 999999;
        background: transparent;
        /* Closed state. We keep the iframe rendered (not display:none) and
           animate the whole opaque card as one unit — toggling display forces
           a repaint that flashes the host page through, and an inner fade let
           the white page show "from the top". visibility+pointer-events keep
           it inert while closed. */
        opacity: 0;
        visibility: hidden;
        pointer-events: none;
        transform: translateY(24px) scale(0.9);
        transform-origin: ${isBottom ? 'bottom' : 'top'} ${isRight ? 'right' : 'left'};
        transition: opacity 0.24s ease, transform 0.42s cubic-bezier(0.26,1.36,0.42,1), visibility 0.24s;
      `;
    },

    // Springy scale-up from the launcher corner on open; quicker, quieter
    // ease-in on close (asymmetric timing feels premium).
    _OPEN_TRANSITION:
      'opacity 0.24s ease, transform 0.42s cubic-bezier(0.26,1.36,0.42,1), visibility 0.24s',
    _CLOSE_TRANSITION:
      'opacity 0.18s ease, transform 0.2s cubic-bezier(0.4,0,1,1), visibility 0.2s',

    showIframe: function () {
      if (!this.iframe) return;
      // Only swap the transition on a real closed→open change. handleResize /
      // expand also call showIframe while already visible — clobbering the
      // transition there would kill the width/height expand animation.
      if (this.iframe.style.opacity !== '1') {
        this.iframe.style.transition = this._OPEN_TRANSITION;
      }
      this.iframe.style.visibility = 'visible';
      this.iframe.style.pointerEvents = 'auto';
      this.iframe.style.opacity = '1';
      this.iframe.style.transform = 'translateY(0) scale(1)';
    },

    hideIframe: function () {
      if (!this.iframe) return;
      this.iframe.style.transition = this._CLOSE_TRANSITION;
      this.iframe.style.opacity = '0';
      this.iframe.style.transform = 'translateY(24px) scale(0.9)';
      this.iframe.style.pointerEvents = 'none';
      this.iframe.style.visibility = 'hidden';
    },

    createButton: function () {
      // Hover/active states live in a stylesheet (not JS mouse listeners) so
      // they never fight inline styles and get proper :active handling.
      if (!document.getElementById('kylo-launcher-styles')) {
        const st = document.createElement('style');
        st.id = 'kylo-launcher-styles';
        st.textContent = `
          #kylo-chat-button:hover {
            transform: scale(1.07);
            box-shadow: 0 14px 30px rgba(15,23,42,0.4);
          }
          #kylo-chat-button:active {
            transform: scale(0.94);
            transition-duration: 0.1s;
          }
          @media (prefers-reduced-motion: reduce) {
            #kylo-chat-button, #kylo-chatbot-iframe { transition: none !important; }
          }
        `;
        document.head.appendChild(st);
      }

      const button = document.createElement('button');
      button.id = 'kylo-chat-button';
      button.type = 'button';
      button.setAttribute('aria-label', 'Open chat');

      button.style.cssText = this.getButtonStyles();

      const icon = document.createElement('div');
      icon.id = 'kylo-chat-button-icon';
      icon.style.cssText = `
        display: flex;
        align-items: center;
        justify-content: center;
        width: 100%;
        height: 100%;
        pointer-events: none;
        transition: opacity 0.16s ease, transform 0.2s cubic-bezier(0.34,1.56,0.64,1);
      `;

      button.appendChild(icon);
      this.buttonIcon = icon;

      // First paint — no animation (avoids a blank flicker on load).
      this.renderButtonIcon(false, false);

      button.onclick = () => this.toggle();

      document.body.appendChild(button);
      this.button = button;
    },

    getButtonStyles: function () {
      const position = this.config.position || 'bottom-right';
      const isBottom = position.includes('bottom');
      const isRight = position.includes('right');

      const primary = this.config.primary_color || '#6366f1';
      const secondary = this.config.secondary_color || primary;  // ✅ CHANGED

      return `
        position: fixed;
        ${isBottom ? 'bottom: 20px;' : 'top: 20px;'}
        ${isRight ? 'right: 20px;' : 'left: 20px;'}
        width: 60px;
        height: 60px;
        border-radius: 999px;
        background: linear-gradient(135deg, ${primary} 0%, ${secondary} 100%);
        border: none;
        cursor: pointer;
        z-index: 999998;
        box-shadow: 0 10px 25px rgba(15,23,42,0.35);
        transition: transform 0.25s ease, box-shadow 0.25s ease, background 0.3s ease, bottom 0.3s ease, top 0.3s ease, left 0.3s ease, right 0.3s ease;
        display: flex;
        align-items: center;
        justify-content: center;
        padding: 0;
        pointer-events: auto;
      `;
    },

    // SVGs for the launcher, keyed to the Appearance panel's launcher_icon
    // values (chat / bubble / sparkle / bot). White stroke to sit on the
    // gradient button.
    launcherIconSvg: function (key) {
      var open = '<svg width="28" height="28" viewBox="0 0 24 24" fill="none" stroke="white" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="display:block">';
      var icons = {
        chat:    open + '<path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/></svg>',
        bubble:  open + '<path d="M7.9 20A9 9 0 1 0 4 16.1L2 22Z"/></svg>',
        sparkle: open + '<path d="M9.94 14.06A2 2 0 0 0 8.5 12.62L2.37 11.04a.5.5 0 0 1 0-.96L8.5 8.5a2 2 0 0 0 1.44-1.44L11.52.92a.5.5 0 0 1 .96 0l1.58 6.14A2 2 0 0 0 15.5 8.5l6.13 1.58a.5.5 0 0 1 0 .96L15.5 12.62a2 2 0 0 0-1.44 1.44l-1.58 6.14a.5.5 0 0 1-.96 0z"/><path d="M20 3v4"/><path d="M22 5h-4"/></svg>',
        bot:     open + '<path d="M12 8V4H8"/><rect width="16" height="12" x="4" y="8" rx="2"/><path d="M2 14h2"/><path d="M20 14h2"/><path d="M15 13v2"/><path d="M9 13v2"/></svg>',
      };
      return icons[key] || icons.chat;
    },

    renderButtonIcon: function (isOpen, animate) {
      if (!this.buttonIcon) return;
      if (animate === undefined) animate = true;

      var closeSvg = '<svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="white" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" style="display:block"><path d="M18 6L6 18M6 6L18 18"/></svg>';
      var svg = isOpen ? closeSvg : this.launcherIconSvg(this.config.launcher_icon);

      if (!animate) {
        this.buttonIcon.innerHTML = svg;
        this.buttonIcon.style.opacity = '1';
        this.buttonIcon.style.transform = 'none';
        return;
      }

      // Cross-fade + rotate: spin the old icon out, swap, spin the new one in.
      var el = this.buttonIcon;
      el.style.opacity = '0';
      el.style.transform = 'rotate(-90deg) scale(0.5)';
      clearTimeout(this._iconSwapTimer);
      this._iconSwapTimer = setTimeout(function () {
        el.innerHTML = svg;
        el.style.opacity = '1';
        el.style.transform = 'rotate(0deg) scale(1)';
      }, 140);
    },

    updateButtonColors: function (primary, secondary) {
      if (!this.button) return;

      // ✅ FIXED: Proper fallback chain
      const buttonPrimary = primary || this.config.primary_color || '#6366f1';
      const buttonSecondary = secondary || this.config.secondary_color || buttonPrimary;

      this.button.style.background = `linear-gradient(135deg, ${buttonPrimary} 0%, ${buttonSecondary} 100%)`;

      // Update config
      if (primary) this.config.primary_color = primary;
      if (secondary) this.config.secondary_color = secondary;

      console.log('✅ Button colors updated:', { primary: buttonPrimary, secondary: buttonSecondary });
    },

    updatePosition: function (position) {
      if (!this.button || !this.iframe) return;

      this.config.position = position;
      const isBottom = position.includes('bottom');
      const isRight = position.includes('right');

      // Update button position with smooth transition
      this.button.style.bottom = isBottom ? '20px' : 'auto';
      this.button.style.top = isBottom ? 'auto' : '20px';
      this.button.style.left = isRight ? 'auto' : '20px';
      this.button.style.right = isRight ? '20px' : 'auto';

      // Update iframe position with smooth transition
      this.iframe.style.bottom = isBottom ? '90px' : 'auto';
      this.iframe.style.top = isBottom ? 'auto' : '90px';
      this.iframe.style.left = isRight ? 'auto' : '20px';
      this.iframe.style.right = isRight ? '20px' : 'auto';

      console.log('✅ Widget position updated to:', position);
    },

    setupMessageListener: function () {
      window.addEventListener('message', (event) => {
        if (!event.data || !event.data.type) return;

        if (event.data.type === 'kylo_update_config' && event.data.config) {
          const newConfig = event.data.config;
          console.log('📨 Widget received config update:', newConfig);

          // ✅ FIXED: Handle both primary_color and secondary_color
          if (newConfig.primary_color || newConfig.secondary_color) {
            this.updateButtonColors(newConfig.primary_color, newConfig.secondary_color);
          }

          // Update position immediately
          if (newConfig.position) {
            this.config.position = newConfig.position;

            // Re-apply button styles with new position
            if (this.button) {
              this.button.style.cssText = this.getButtonStyles();
            }

            // Re-apply iframe styles with new position
            if (this.iframe) {
              this.iframe.style.cssText = this.getIframeStyles();
              if (this.isOpen) {
                this.showIframe();
              }
            }

            console.log('✅ Widget position updated to:', newConfig.position);
          }

          // Live launcher-icon change (dashboard preview)
          if (newConfig.launcher_icon && newConfig.launcher_icon !== this.config.launcher_icon) {
            this.config.launcher_icon = newConfig.launcher_icon;
            this.renderButtonIcon(this.isOpen);
          }

          // Forward to iframe if it exists
          if (this.iframe && this.iframe.contentWindow) {
            setTimeout(() => {
              this.iframe.contentWindow.postMessage(event.data, '*');
            }, 50);
          }
        }

        if (event.data.type === 'kylo_close' || event.data.type === 'kylo_minimize') {
          this.close();
        }

        if (event.data.type === 'kylo_toggle_expand') {
          this.toggleExpand(event.data.expanded);
        }
      });
    },

    /* ── Host-page theme sync (theme: "auto") ──────────────────────────
       The chat panel lives in an iframe, so its own prefers-color-scheme only
       tracks the visitor's OS — not the host page's manual light/dark toggle.
       When the agent's theme is "auto", the loader (which CAN read the page)
       detects the page's effective theme, pushes it into the widget, and keeps
       it in sync as the page toggles. */
    detectHostTheme: function () {
      try {
        var de = document.documentElement, b = document.body;
        var attrs = ['data-theme', 'data-bs-theme', 'data-color-mode', 'data-mode', 'color-scheme'];
        for (var i = 0; i < attrs.length; i++) {
          var v = ((de.getAttribute(attrs[i]) || (b && b.getAttribute(attrs[i])) || '') + '').toLowerCase();
          if (v.indexOf('dark') > -1) return 'dark';
          if (v.indexOf('light') > -1) return 'light';
        }
        if (de.classList.contains('dark') || (b && b.classList.contains('dark'))) return 'dark';
        if (de.classList.contains('light') || (b && b.classList.contains('light'))) return 'light';
        // Fallback: luminance of the page's actual background colour — works
        // no matter how the site implements dark mode.
        var bg = this._bgColor(b) || this._bgColor(de);
        if (bg) {
          var m = bg.match(/rgba?\(([^)]+)\)/);
          if (m) {
            var p = m[1].split(',');
            var r = parseFloat(p[0]) / 255, g = parseFloat(p[1]) / 255, bl = parseFloat(p[2]) / 255;
            var luma = 0.2126 * r + 0.7152 * g + 0.0722 * bl;
            return luma < 0.5 ? 'dark' : 'light';
          }
        }
      } catch (e) {}
      return (window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches) ? 'dark' : 'light';
    },

    _bgColor: function (el) {
      if (!el) return null;
      var c = getComputedStyle(el).backgroundColor;
      if (!c || c === 'transparent' || c === 'rgba(0, 0, 0, 0)') return null;
      return c;
    },

    setupHostThemeSync: function () {
      if ((this.config.theme || 'light') !== 'auto') return;  // only in "auto"
      var self = this;
      var push = function () {
        var t = self.detectHostTheme();
        if (t === self._lastHostTheme) return;
        self._lastHostTheme = t;
        if (self.iframe && self.iframe.contentWindow) {
          self.iframe.contentWindow.postMessage(
            { type: 'kylo_update_config', config: { theme: t }, source: 'kylo-host-theme' }, '*'
          );
        }
      };
      // Push once the iframe can receive messages (plus a short retry).
      if (this.iframe) {
        this.iframe.addEventListener('load', push);
        setTimeout(push, 400);
      }
      // Re-sync when the host toggles its theme (attribute / class changes)…
      try {
        var mo = new MutationObserver(push);
        mo.observe(document.documentElement, {
          attributes: true,
          attributeFilter: ['class', 'style', 'data-theme', 'data-bs-theme', 'data-color-mode', 'data-mode'],
        });
        if (document.body) {
          mo.observe(document.body, { attributes: true, attributeFilter: ['class', 'style', 'data-theme'] });
        }
      } catch (e) {}
      // …or when the OS preference changes (pages that follow the system).
      if (window.matchMedia) {
        var mql = window.matchMedia('(prefers-color-scheme: dark)');
        if (mql.addEventListener) mql.addEventListener('change', push);
        else if (mql.addListener) mql.addListener(push);
      }
    },

    /* ── Unread badge ──────────────────────────────────────────────
       A child of the launcher itself, so it can never drift out of
       alignment when the button moves or the page resizes. */
    createBadge: function () {
      if (!this.button) return;
      const badge = document.createElement('div');
      badge.id = 'kylo-unread-badge';
      badge.style.cssText = `
        position: absolute;
        top: -2px;
        right: -2px;
        width: 16px;
        height: 16px;
        border-radius: 50%;
        background: #ef4444;
        border: 2px solid #ffffff;
        display: none;
        align-items: center;
        justify-content: center;
        font-size: 10px;
        font-weight: 700;
        color: #fff;
        font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
        pointer-events: none;
        transition: transform 0.25s cubic-bezier(0.34,1.56,0.64,1), opacity 0.2s ease;
        transform: scale(0);
        opacity: 0;
      `;
      this.button.appendChild(badge);
      this.badge = badge;
    },

    repositionBadge: function () {
      /* No-op: the badge is anchored inside the launcher button. */
    },

    showBadge: function () {
      if (!this.badge || this.isOpen) return;
      this.badge.style.display = 'flex';
      requestAnimationFrame(() => {
        this.badge.style.transform = 'scale(1)';
        this.badge.style.opacity   = '1';
      });
    },

    hideBadge: function () {
      if (!this.badge) return;
      this.badge.style.transform = 'scale(0)';
      this.badge.style.opacity   = '0';
      setTimeout(() => { if (this.badge) this.badge.style.display = 'none'; }, 200);
    },

    /* ── Proactive bubble ──────────────────────────────────────────── */
    scheduleProactiveBubble: function () {
      // Only suppress if explicitly dismissed during this JS session
      if (this._bubbleDismissed) return;

      setTimeout(() => {
        if (!this.isOpen && !this._bubbleDismissed) this.showProactiveBubble();
      }, 3000);
    },

    showProactiveBubble: function () {
      if (this.bubble || this.isOpen) return;

      const position  = this.config.position || 'bottom-right';
      const isBottom  = position.includes('bottom');
      const isRight   = position.includes('right');
      const primary   = this.config.primary_color || '#6366f1';
      const secondary = this.config.secondary_color || primary;

      const proactiveMsg = (this.config.proactive_message || '').trim()
        || 'Hi there! 👋 Need help with anything?';
      const botName = (this.config.bot_name || 'Assistant').trim();

      const avatarUrl = this.config.bot_avatar || '';
      const hasAvatar = avatarUrl && avatarUrl.startsWith('http');
      const initial   = botName.charAt(0).toUpperCase();

      // Theme-aware palette: follow the widget theme ('auto' → host page).
      const themePref = this.config.theme || 'light';
      const isDark = themePref === 'dark' ||
        (themePref === 'auto' && this.detectHostTheme() === 'dark');
      const P = isDark ? {
        bg: '#111a2e', border: 'rgba(255,255,255,0.08)', divider: '#1a2540',
        name: '#e6eaf2', sub: '#8b96ab', msg: '#cdd6e4', dot: '#3b4a6b',
        closeIdle: '#8b96ab', closeHoverBg: '#1a2540', closeHover: '#cdd6e4',
        shadow: '0 12px 40px rgba(0,0,0,0.5), 0 3px 10px rgba(0,0,0,0.3)'
      } : {
        bg: '#ffffff', border: 'rgba(0,0,0,0.05)', divider: '#f1f5f9',
        name: '#0f172a', sub: '#64748b', msg: '#1e293b', dot: '#cbd5e1',
        closeIdle: '#94a3b8', closeHoverBg: '#f1f5f9', closeHover: '#475569',
        shadow: '0 12px 40px rgba(15,23,42,0.16), 0 3px 10px rgba(15,23,42,0.07)'
      };

      // Inject CSS once (typing dots + hover only — no entrance animation)
      if (!document.getElementById('kylo-bubble-styles')) {
        const s = document.createElement('style');
        s.id = 'kylo-bubble-styles';
        s.textContent = `
          @keyframes kyloTyping {
            0%,80%,100% { transform:scale(0.55); opacity:0.3; }
            40%          { transform:scale(1);    opacity:1;   }
          }
          @keyframes kyloPulseRing {
            0%   { transform:scale(1);    opacity:0.55; }
            100% { transform:scale(1.65); opacity:0;    }
          }
          #kylo-bubble-cta { transition: filter 0.15s; }
          #kylo-proactive-bubble:hover #kylo-bubble-cta { filter: brightness(1.1); }
        `;
        document.head.appendChild(s);
      }

      // Pulse ring behind launcher
      const ring = document.createElement('div');
      ring.id = 'kylo-pulse-ring';
      ring.style.cssText = `
        position: fixed;
        ${isBottom ? 'bottom: 10px;' : 'top: 10px;'}
        ${isRight  ? 'right: 10px;'  : 'left: 10px;'}
        width: 80px; height: 80px;
        border-radius: 50%;
        background: ${primary};
        z-index: 999996;
        pointer-events: none;
        animation: kyloPulseRing 1.4s ease-out infinite;
      `;
      document.body.appendChild(ring);
      this._pulseRing = ring;

      const bubble = document.createElement('div');
      bubble.id = 'kylo-proactive-bubble';
      // Start hidden — rAF will trigger the CSS transition
      bubble.style.cssText = `
        position: fixed;
        ${isBottom ? 'bottom: 90px;' : 'top: 90px;'}
        ${isRight  ? 'right: 16px;'  : 'left: 16px;'}
        width: 272px;
        background: ${P.bg};
        border-radius: 18px;
        box-shadow: ${P.shadow};
        z-index: 999997;
        font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
        cursor: pointer;
        border: 1px solid ${P.border};
        overflow: visible;
        opacity: 0;
        transform: translateY(14px) scale(0.93);
        transition: opacity 0.35s ease, transform 0.35s cubic-bezier(0.34,1.56,0.64,1);
      `;

      const tailSide  = isRight ? 'right:20px;left:auto;' : 'left:20px;right:auto;';
      const tailEdge  = isBottom ? 'bottom:-7px;top:auto;' : 'top:-7px;bottom:auto;';
      const tailRot   = isBottom ? '45deg' : '225deg';

      bubble.innerHTML = `
        <div style="padding:14px 14px 12px;display:flex;align-items:center;gap:10px;border-bottom:1px solid ${P.divider};">
          <div style="
            position:relative;flex-shrink:0;
            width:38px;height:38px;border-radius:50%;
            background:linear-gradient(135deg,${primary} 0%,${secondary} 100%);
            display:flex;align-items:center;justify-content:center;
            overflow:hidden;
            box-shadow:0 0 0 3px ${P.bg},0 0 0 5px ${primary}33;
          ">
            ${hasAvatar
              ? `<img src="${avatarUrl}" style="width:100%;height:100%;object-fit:cover;border-radius:50%;" />`
              : `<span style="font-size:15px;font-weight:800;color:#fff;letter-spacing:-0.5px;">${initial}</span>`
            }
          </div>
          <div style="flex:1;min-width:0;">
            <div style="font-size:13px;font-weight:700;color:${P.name};line-height:1.3;">${botName}</div>
            <div style="font-size:11px;color:${P.sub};margin-top:1px;">Typically replies instantly</div>
          </div>
          <button id="kylo-bubble-close" style="
            background:transparent;border:none;cursor:pointer;
            width:26px;height:26px;border-radius:50%;
            display:flex;align-items:center;justify-content:center;
            color:${P.closeIdle};font-size:16px;line-height:1;
            transition:background 0.15s,color 0.15s;
            flex-shrink:0;margin-right:-2px;margin-top:-2px;
          " title="Dismiss">
            <svg width="14" height="14" viewBox="0 0 14 14" fill="none">
              <path d="M10.5 3.5L3.5 10.5M3.5 3.5L10.5 10.5" stroke="currentColor" stroke-width="1.75" stroke-linecap="round"/>
            </svg>
          </button>
        </div>
        <div style="padding:12px 14px 14px;">
          <div id="kylo-bubble-typing" style="display:flex;align-items:center;gap:5px;height:24px;">
            <span style="width:7px;height:7px;border-radius:50%;background:${P.dot};animation:kyloTyping 1.2s ease-in-out infinite;"></span>
            <span style="width:7px;height:7px;border-radius:50%;background:${P.dot};animation:kyloTyping 1.2s ease-in-out 0.2s infinite;"></span>
            <span style="width:7px;height:7px;border-radius:50%;background:${P.dot};animation:kyloTyping 1.2s ease-in-out 0.4s infinite;"></span>
          </div>
          <div id="kylo-bubble-msg" style="display:none;">
            <p style="margin:0;font-size:14px;line-height:1.55;color:${P.msg};">${proactiveMsg}</p>
            <div id="kylo-bubble-cta" style="
              margin-top:11px;
              display:inline-flex;align-items:center;gap:6px;
              background:linear-gradient(135deg,${primary} 0%,${secondary} 100%);
              color:#fff;font-size:12px;font-weight:600;letter-spacing:0.1px;
              padding:7px 13px;border-radius:999px;
              box-shadow:0 4px 14px ${primary}44;
              transition:filter 0.15s;
              user-select:none;
            ">
              <svg width="12" height="12" viewBox="0 0 24 24" fill="none">
                <path d="M21 11.5C21.0034 12.8199 20.6951 14.1219 20.1 15.3C19.3944 16.7118 18.3098 17.8992 16.9674 18.7293C15.6251 19.5594 14.0782 19.9994 12.5 20C11.1801 20.0035 9.87812 19.6951 8.7 19.1L3 21L4.9 15.3C4.30493 14.1219 3.99656 12.8199 4 11.5C4.00061 9.92179 4.44061 8.37488 5.27072 7.03258C6.10083 5.69028 7.28825 4.6056 8.7 3.90003C9.87812 3.30496 11.1801 2.99659 12.5 3.00003H13C15.0843 3.11502 17.053 3.99479 18.5291 5.47089C20.0052 6.94699 20.885 8.91568 21 11V11.5Z" stroke="white" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"/>
              </svg>
              Reply
            </div>
          </div>
        </div>
        <div style="
          position:absolute;${tailEdge}${tailSide}
          width:13px;height:13px;background:${P.bg};
          border-right:1px solid ${P.border};
          border-bottom:1px solid ${P.border};
          transform:rotate(${tailRot});
        "></div>
      `;

      document.body.appendChild(bubble);
      this.bubble = bubble;

      // Trigger entrance via rAF — reliable across all browsers
      requestAnimationFrame(() => {
        requestAnimationFrame(() => {
          bubble.style.opacity   = '1';
          bubble.style.transform = 'translateY(0) scale(1)';
        });
      });

      // Show the actual message after typing dots animation
      setTimeout(() => {
        const typing = bubble.querySelector('#kylo-bubble-typing');
        const msg    = bubble.querySelector('#kylo-bubble-msg');
        if (typing) { typing.style.transition = 'opacity 0.2s'; typing.style.opacity = '0'; }
        setTimeout(() => {
          if (typing) typing.style.display = 'none';
          if (msg) {
            msg.style.display = 'block';
            msg.style.opacity = '0';
            msg.style.transition = 'opacity 0.25s ease';
            requestAnimationFrame(() => { requestAnimationFrame(() => { msg.style.opacity = '1'; }); });
          }
        }, 200);
      }, 1400);

      // Show badge on button
      this.showBadge();

      // Hover effect on close button
      const closeBtn = bubble.querySelector('#kylo-bubble-close');
      if (closeBtn) {
        closeBtn.onmouseenter = () => { closeBtn.style.background = P.closeHoverBg; closeBtn.style.color = P.closeHover; };
        closeBtn.onmouseleave = () => { closeBtn.style.background = 'transparent'; closeBtn.style.color = P.closeIdle; };
        closeBtn.onclick = (e) => { e.stopPropagation(); this.dismissBubble(); };
      }

      // Click anywhere on bubble → open widget
      bubble.onclick = (e) => {
        if (closeBtn && (e.target === closeBtn || closeBtn.contains(e.target))) return;
        this.dismissBubble();
        this.open();
      };

      // Auto-dismiss after 12 seconds
      this._bubbleTimeout = setTimeout(() => this.dismissBubble(), 12000);
    },

    dismissBubble: function () {
      if (!this.bubble) return;
      clearTimeout(this._bubbleTimeout);

      this.bubble.style.opacity   = '0';
      this.bubble.style.transform = 'translateY(10px) scale(0.94)';
      this.bubble.style.transition = 'opacity 0.25s ease, transform 0.25s ease';

      setTimeout(() => {
        if (this.bubble) { this.bubble.remove(); this.bubble = null; }
      }, 250);

      // Remove pulse ring
      if (this._pulseRing) { this._pulseRing.remove(); this._pulseRing = null; }

      // Suppress for the rest of this JS session
      this._bubbleDismissed = true;
    },

    toggle: function () {
      if (!this.iframe || !this.button) return;

      this.isOpen = !this.isOpen;

      if (this.isOpen) {
        this.showIframe();
        this.button.setAttribute('aria-label', 'Close chat');
        this.renderButtonIcon(true);
        this.trackEvent('widget_opened');
        // Dismiss bubble + badge when user opens the widget
        this.dismissBubble();
        this.hideBadge();
      } else {
        this.hideIframe();
        this.button.setAttribute('aria-label', 'Open chat');
        this.renderButtonIcon(false);
        this.trackEvent('widget_closed');
      }

      this.handleResize();
    },

    attachEventListeners: function () {
      // Launcher hover/active handled in CSS (see createButton).
      window.addEventListener('resize', () => this.handleResize());
    },

    handleResize: function () {
      if (!this.iframe) return;

      if (window.innerWidth <= 768 && this.isOpen) {
        // Mobile: full screen. maxHeight must be cleared — the iframe is
        // created with max-height: calc(100vh - 120px), which would leave a
        // 120px gap at the bottom of the "full screen" chat.
        var s = this.iframe.style;
        s.maxHeight = 'none';
        s.width = '100%';
        s.height = '100%';
        s.bottom = '0';
        s.right = '0';
        s.left = '0';
        s.top = '0';
        s.borderRadius = '0';
      } else if (this.isExpanded) {
        // Recompute the expanded pixel geometry for the new viewport.
        this.applyExpandedSize();
        if (this.isOpen) this.showIframe();
      } else {
        this.applyDockedSize();
        if (this.isOpen) this.showIframe();
      }

      // Full-screen chat has its own header ✕ — the floating launcher would
      // just sit on top of the conversation. Hide it while open on mobile.
      this.updateLauncherVisibility();
    },

    updateLauncherVisibility: function () {
      if (!this.button) return;
      var fullscreen = this.isOpen && window.innerWidth <= 768;
      this.button.style.display = fullscreen ? 'none' : '';
    },

    // Apply expanded geometry using EXPLICIT PIXELS computed from the live
    // viewport. CSS calc()/vh/min() strings on a position:fixed replaced
    // element proved unreliable across the show/hide transition + reflows
    // (width applied but top/height didn't). Pixels are unambiguous.
    // Shared easing for the expand/collapse geometry change. We animate the
    // size AND the offset edges so the iframe's anchored corner stays pinned
    // and the box grows/shrinks in place instead of jumping.
    _EXPAND_TRANSITION:
      'width 0.32s cubic-bezier(0.16,1,0.3,1), ' +
      'height 0.32s cubic-bezier(0.16,1,0.3,1), ' +
      'top 0.32s cubic-bezier(0.16,1,0.3,1), ' +
      'bottom 0.32s cubic-bezier(0.16,1,0.3,1), ' +
      'left 0.32s cubic-bezier(0.16,1,0.3,1), ' +
      'right 0.32s cubic-bezier(0.16,1,0.3,1), ' +
      'opacity 0.26s ease, ' +
      'transform 0.28s cubic-bezier(0.16,1,0.3,1)',

    applyExpandedSize: function () {
      if (!this.iframe) return;
      var position = this.config.position || 'bottom-right';
      var isBottom = position.indexOf('bottom') !== -1;
      var isRight = position.indexOf('right') !== -1;
      var w = Math.min(720, window.innerWidth - 40);
      var h = window.innerHeight - 40;
      var s = this.iframe.style;
      s.transition  = this._EXPAND_TRANSITION;
      s.willChange  = 'width, height, top, bottom';
      s.maxHeight   = 'none';
      s.width       = w + 'px';
      s.height      = h + 'px';
      // Keep the SAME anchor edge as the docked state — only its value
      // changes — so the box never re-anchors mid-animation.
      if (isBottom) { s.bottom = '20px'; s.top = 'auto'; }
      else          { s.top = '20px';    s.bottom = 'auto'; }
      s.left        = isRight ? 'auto' : '20px';
      s.right       = isRight ? '20px' : 'auto';
      s.borderRadius = '16px';
    },

    applyDockedSize: function () {
      if (!this.iframe) return;
      var position = this.config.position || 'bottom-right';
      var isBottom = position.indexOf('bottom') !== -1;
      var isRight = position.indexOf('right') !== -1;
      var h = Math.min(600, window.innerHeight - 120);
      var s = this.iframe.style;
      s.transition  = this._EXPAND_TRANSITION;
      s.willChange  = 'width, height, top, bottom';
      s.maxHeight   = 'none';
      s.width       = '400px';
      s.height      = h + 'px';
      if (isBottom) { s.bottom = '90px'; s.top = 'auto'; }
      else          { s.top = '90px';    s.bottom = 'auto'; }
      s.left        = isRight ? 'auto' : '20px';
      s.right       = isRight ? '20px' : 'auto';
      s.borderRadius = '16px';
    },

    toggleExpand: function (expanded) {
      if (!this.iframe) return;
      this.isExpanded = expanded;
      if (expanded) this.applyExpandedSize();
      else this.applyDockedSize();
    },

    trackEvent: function (eventName) {
      // Analytics hook
    }
  };

  // Expose global API
  window.kylo = function (action, config) {
    if (action === 'init') {
      KyloWidget.init(config || {});
    } else if (action === 'open') {
      KyloWidget.open();
    } else if (action === 'close') {
      KyloWidget.close();
    } else {
      console.warn('Kylo Widget: Unknown action:', action);
    }
  };

  // Process queued calls
  if (queuedCalls && queuedCalls.length) {
    queuedCalls.forEach(function (args) {
      window.kylo.apply(null, args);
    });
  }
})();