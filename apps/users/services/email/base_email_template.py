# apps/users/services/email/base_email_template.py
"""
Kylo Branded Email Template System

Uses official Kylo brand colors extracted from your theme configuration:
- Primary: #0D7FFF (Kylo blue)
- Success: #10B981 (Emerald green)
- Warning: #F59E0B (Amber)
- Error: #EF4444 (Red)
"""

from typing import Optional, Dict, Any


class KyloEmailStyles:
    """Kylo brand email styling configuration"""
    
    # === Kylo Brand Colors (from theme.js) ===
    KYLO_BLUE = "#0D7FFF"
    KYLO_BLUE_LIGHT = "#E6F4FF"
    KYLO_BLUE_DARK = "#0A66CC"
    KYLO_BLUE_DARKER = "#084D99"
    
    # === Semantic Colors ===
    SUCCESS_COLOR = "#10B981"
    SUCCESS_LIGHT = "#D1FAE5"
    WARNING_COLOR = "#F59E0B"
    WARNING_LIGHT = "#FEF3C7"
    ERROR_COLOR = "#EF4444"
    ERROR_LIGHT = "#FEE2E2"
    
    # === Neutral Colors ===
    BG_LIGHT = "#F9FAFB"
    BG_WHITE = "#FFFFFF"
    BG_GRAY = "#F3F4F6"
    
    # === Text Colors ===
    TEXT_PRIMARY = "#111827"
    TEXT_SECONDARY = "#6B7280"
    TEXT_MUTED = "#9CA3AF"
    
    # === Border Colors ===
    BORDER_COLOR = "#E5E7EB"
    BORDER_LIGHT = "#F3F4F6"
    
    # === Typography ===
    FONT_FAMILY = "-apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, 'Helvetica Neue', Arial, sans-serif"
    FONT_SIZE_SMALL = "12px"
    FONT_SIZE_NORMAL = "14px"
    FONT_SIZE_MEDIUM = "16px"
    FONT_SIZE_LARGE = "18px"
    FONT_SIZE_HEADING = "24px"
    FONT_SIZE_TITLE = "28px"
    
    # === Spacing ===
    SPACING_SMALL = "10px"
    SPACING_MEDIUM = "20px"
    SPACING_LARGE = "30px"
    SPACING_XL = "40px"
    
    # === Border Radius ===
    RADIUS_SMALL = "6px"
    RADIUS_MEDIUM = "8px"
    RADIUS_LARGE = "12px"
    RADIUS_XL = "16px"


class KyloEmailComponents:
    """Reusable Kylo-branded email components"""
    
    @staticmethod
    def header(logo_url: Optional[str] = None, brand_name: str = "Kylo",
               logo_url_dark: Optional[str] = None) -> str:
        if logo_url and logo_url_dark:
            # Light/dark logo swap, toggled by the prefers-color-scheme rule in
            # build_html's <style>. Dark img is hidden by default; the media
            # query flips them on dark-mode clients (Apple Mail, iOS, etc.).
            return f"""
            <div style="text-align: left; padding: 28px 30px 12px 30px;">
                <img src="{logo_url}" alt="{brand_name}" width="110" class="kylo-logo-light" style="width: 110px; max-width: 110px; height: auto; display: inline-block;">
                <img src="{logo_url_dark}" alt="{brand_name}" width="110" class="kylo-logo-dark" style="width: 110px; max-width: 110px; height: auto; display: none; mso-hide: all;">
            </div>
            """
        if logo_url:
            return f"""
            <div style="text-align: left; padding: 28px 30px 12px 30px;">
                <img src="{logo_url}" alt="{brand_name}" width="110" style="width: 110px; max-width: 110px; height: auto; display: inline-block;">
            </div>
            """
        return f"""
        <div style="text-align: left; padding: 28px 30px 12px 30px;">
            <h1 style="
                color: {KyloEmailStyles.KYLO_BLUE}; 
                margin: 0; 
                font-size: {KyloEmailStyles.FONT_SIZE_TITLE}; 
                font-weight: 700;
                letter-spacing: -0.5px;
            ">
                {brand_name}
            </h1>
        </div>
        """
    
    @staticmethod
    def footer(
        brand_name: str = "Kylo",
        support_email: Optional[str] = None,
        social_links: Optional[Dict[str, str]] = None,
        company_address: Optional[str] = None
    ) -> str:
        support_section = ""
        if support_email:
            support_section = f"""
            <p style="margin: 15px 0; color: {KyloEmailStyles.TEXT_SECONDARY}; font-size: {KyloEmailStyles.FONT_SIZE_SMALL};">
                Need help? Contact us at 
                <a href="mailto:{support_email}" style="color: {KyloEmailStyles.KYLO_BLUE}; text-decoration: none; font-weight: 600;">
                    {support_email}
                </a>
            </p>
            """
        
        social_section = ""
        if social_links:
            social_items = [
                f'<a href="{url}" style="color: {KyloEmailStyles.KYLO_BLUE}; text-decoration: none; margin: 0 8px; font-weight: 500;">{platform}</a>'
                for platform, url in social_links.items()
            ]
            social_section = f"""
            <p style="margin: 20px 0 10px 0; font-size: {KyloEmailStyles.FONT_SIZE_SMALL};">
                {''.join(social_items)}
            </p>
            """
        
        address_section = ""
        if company_address:
            address_section = f"""
            <p style="margin: 15px 0; color: {KyloEmailStyles.TEXT_MUTED}; font-size: {KyloEmailStyles.FONT_SIZE_SMALL};">
                {company_address}
            </p>
            """
        
        return f"""
        <div style="
            text-align: center; 
            padding: 30px 20px; 
            border-top: 2px solid {KyloEmailStyles.BORDER_LIGHT}; 
            margin-top: 40px;
            background-color: {KyloEmailStyles.BG_LIGHT};
        ">
            <p style="margin: 0 0 10px 0; color: {KyloEmailStyles.TEXT_PRIMARY}; font-size: {KyloEmailStyles.FONT_SIZE_NORMAL}; font-weight: 600;">
                {brand_name} Team
            </p>
            {support_section}
            {social_section}
            <p style="margin: 15px 0 5px 0; color: {KyloEmailStyles.TEXT_MUTED}; font-size: {KyloEmailStyles.FONT_SIZE_SMALL};">
                This is an automated email, please do not reply.
            </p>
            {address_section}
            <p style="margin: 20px 0 0 0; color: {KyloEmailStyles.TEXT_MUTED}; font-size: {KyloEmailStyles.FONT_SIZE_SMALL};">
                © 2024 {brand_name}. All rights reserved.
            </p>
        </div>
        """
    
    @staticmethod
    def kylo_footer(
        prefs_url: str = "#",
        help_url: str = "#",
        privacy_url: str = "#",
        legal_name: str = "Kylo Technologies Pvt Ltd",
        address: str = "Noida, Uttar Pradesh, India",
    ) -> str:
        """Compact sign-off footer (company • address • prefs/help/privacy).

        Used by emails that pass show_footer=False to build_html so they can
        render this in-body instead of the default 'automated email' footer."""
        S = KyloEmailStyles
        return f"""
        <div style="border-top: 1px solid {S.BORDER_COLOR}; margin-top: 28px; padding-top: 18px;">
            <p style="font-size: 13px; font-weight: 700; color: {S.TEXT_PRIMARY}; margin: 0 0 4px 0;">{legal_name}</p>
            <p style="font-size: 12px; color: {S.TEXT_MUTED}; margin: 0 0 10px 0;">{address}</p>
            <p style="font-size: 12px; margin: 0 0 6px 0;">
                <a href="{prefs_url}" style="color: {S.TEXT_SECONDARY}; text-decoration: underline;">Manage email preferences</a>
                &nbsp;·&nbsp;
                <a href="{help_url}" style="color: {S.TEXT_SECONDARY}; text-decoration: underline;">Help center</a>
                &nbsp;·&nbsp;
                <a href="{privacy_url}" style="color: {S.TEXT_SECONDARY}; text-decoration: underline;">Privacy</a>
            </p>
            <p style="font-size: 12px; color: {S.TEXT_MUTED}; margin: 0;">You're receiving this because you have a Kylo account.</p>
        </div>
        """

    @staticmethod
    def button(text: str, url: str, style: str = "primary") -> str:
        button_styles = {
            "primary": {"bg": KyloEmailStyles.KYLO_BLUE, "text": "#FFFFFF"},
            "success": {"bg": KyloEmailStyles.SUCCESS_COLOR, "text": "#FFFFFF"},
            "secondary": {"bg": KyloEmailStyles.BG_WHITE, "text": KyloEmailStyles.TEXT_PRIMARY},
            "ghost": {"bg": KyloEmailStyles.KYLO_BLUE_LIGHT, "text": KyloEmailStyles.KYLO_BLUE},
        }
        colors = button_styles.get(style, button_styles["primary"])
        border_style = f"border: 2px solid {KyloEmailStyles.BORDER_COLOR};" if style == "secondary" else ""
        
        return f"""
        <div style="text-align: center; margin: 30px 0;">
            <a href="{url}" style="
                background-color: {colors['bg']}; 
                color: {colors['text']}; 
                padding: 14px 32px; 
                text-decoration: none; 
                border-radius: {KyloEmailStyles.RADIUS_LARGE}; 
                display: inline-block; 
                font-weight: 600;
                font-size: {KyloEmailStyles.FONT_SIZE_MEDIUM};
                {border_style}
                box-shadow: 0 2px 8px rgba(13, 127, 255, 0.15);
            ">
                {text}
            </a>
        </div>
        """
    
    @staticmethod
    def link_fallback(url: str) -> str:
        return f"""
        <p style="font-size: {KyloEmailStyles.FONT_SIZE_SMALL}; color: {KyloEmailStyles.TEXT_SECONDARY}; margin-top: 20px; text-align: center; line-height: 1.6;">
            Or copy and paste this link into your browser:<br>
            <a href="{url}" style="color: {KyloEmailStyles.KYLO_BLUE}; word-break: break-all; text-decoration: none; font-weight: 500;">{url}</a>
        </p>
        """
    
    @staticmethod
    def info_box(content: str, style: str = "info") -> str:
        box_styles = {
            "info":    {"bg": KyloEmailStyles.KYLO_BLUE_LIGHT, "border": KyloEmailStyles.KYLO_BLUE},
            "success": {"bg": KyloEmailStyles.SUCCESS_LIGHT,   "border": KyloEmailStyles.SUCCESS_COLOR},
            "warning": {"bg": KyloEmailStyles.WARNING_LIGHT,   "border": KyloEmailStyles.WARNING_COLOR},
            "error":   {"bg": KyloEmailStyles.ERROR_LIGHT,     "border": KyloEmailStyles.ERROR_COLOR},
        }
        colors = box_styles.get(style, box_styles["info"])
        
        return f"""
        <div style="
            background-color: {colors['bg']}; 
            border-left: 4px solid {colors['border']}; 
            padding: 16px 20px; 
            margin: 20px 0; 
            border-radius: {KyloEmailStyles.RADIUS_MEDIUM};
        ">
            <p style="margin: 0; color: {KyloEmailStyles.TEXT_PRIMARY}; font-size: {KyloEmailStyles.FONT_SIZE_NORMAL}; line-height: 1.6;">
                {content}
            </p>
        </div>
        """
    
    @staticmethod
    def divider() -> str:
        return f'<hr style="border: none; border-top: 1px solid {KyloEmailStyles.BORDER_COLOR}; margin: 30px 0;">'
    
    @staticmethod
    def spacer(height: str = "20px") -> str:
        return f'<div style="height: {height};"></div>'
    
    @staticmethod
    def feature_list(items: list) -> str:
        list_items = "".join(f"""
            <li style="margin-bottom: 12px; color: {KyloEmailStyles.TEXT_PRIMARY}; font-size: {KyloEmailStyles.FONT_SIZE_NORMAL}; line-height: 1.6;">
                <span style="color: {KyloEmailStyles.KYLO_BLUE}; font-weight: 600;">✓</span> {item}
            </li>
        """ for item in items)
        return f'<ul style="list-style: none; padding: 0; margin: 20px 0;">{list_items}</ul>'
    
    @staticmethod
    def card(title: str, content: str, icon: str = "🎯") -> str:
        return f"""
        <div style="
            background-color: {KyloEmailStyles.BG_WHITE}; 
            border: 2px solid {KyloEmailStyles.BORDER_COLOR}; 
            border-radius: {KyloEmailStyles.RADIUS_LARGE}; 
            padding: 24px;
            margin: 20px 0;
            box-shadow: 0 2px 4px rgba(0, 0, 0, 0.05);
        ">
            <h3 style="color: {KyloEmailStyles.TEXT_PRIMARY}; font-size: {KyloEmailStyles.FONT_SIZE_LARGE}; font-weight: 600; margin: 0 0 12px 0;">
                <span style="margin-right: 8px;">{icon}</span>{title}
            </h3>
            <p style="color: {KyloEmailStyles.TEXT_SECONDARY}; font-size: {KyloEmailStyles.FONT_SIZE_NORMAL}; line-height: 1.6; margin: 0;">
                {content}
            </p>
        </div>
        """


class KyloEmailTemplate:
    """Kylo-branded email template"""
    
    def __init__(
        self,
        brand_name: str = "Kylo",
        logo_url: Optional[str] = None,
        support_email: Optional[str] = None,
        social_links: Optional[Dict[str, str]] = None,
        company_address: Optional[str] = None,
        logo_url_dark: Optional[str] = None
    ):
        self.brand_name = brand_name
        self.logo_url = logo_url
        self.logo_url_dark = logo_url_dark
        self.support_email = support_email
        self.social_links = social_links
        self.company_address = company_address
    
    def build_html(
        self,
        title: str,
        greeting: str,
        body_content: str,
        show_header: bool = True,
        show_footer: bool = True,
        preheader: Optional[str] = None
    ) -> str:
        header = KyloEmailComponents.header(self.logo_url, self.brand_name, self.logo_url_dark) if show_header else ""
        footer = KyloEmailComponents.footer(
            self.brand_name, self.support_email, self.social_links, self.company_address
        ) if show_footer else ""
        
        preheader_html = f'<div style="display: none; max-height: 0px; overflow: hidden;">{preheader}</div>' if preheader else ""
        
        return f"""
        <!DOCTYPE html>
        <html lang="en">
        <head>
            <meta charset="UTF-8">
            <meta name="viewport" content="width=device-width, initial-scale=1.0">
            <meta http-equiv="X-UA-Compatible" content="IE=edge">
            <meta name="color-scheme" content="light dark">
            <meta name="supported-color-schemes" content="light dark">
            <title>{title}</title>
            <style>
                @media (prefers-color-scheme: dark) {{
                    .kylo-logo-light {{ display: none !important; }}
                    .kylo-logo-dark  {{ display: inline-block !important; }}
                }}
            </style>
        </head>
        <body style="
            margin: 0; padding: 0; 
            font-family: {KyloEmailStyles.FONT_FAMILY}; 
            line-height: 1.6; 
            color: {KyloEmailStyles.TEXT_PRIMARY}; 
            background-color: {KyloEmailStyles.BG_LIGHT};
        ">
            {preheader_html}
            <div style="
                max-width: 600px; margin: 20px auto; 
                background-color: {KyloEmailStyles.BG_WHITE}; 
                border-radius: {KyloEmailStyles.RADIUS_XL}; 
                overflow: hidden;
                box-shadow: 0 4px 12px rgba(0, 0, 0, 0.08);
            ">
                {header}
                <div style="padding: 0 {KyloEmailStyles.SPACING_LARGE} {KyloEmailStyles.SPACING_LARGE} {KyloEmailStyles.SPACING_LARGE};">
                    <h2 style="
                        color: {KyloEmailStyles.TEXT_PRIMARY}; margin: 0 0 20px 0; 
                        font-size: {KyloEmailStyles.FONT_SIZE_HEADING}; font-weight: 700; letter-spacing: -0.5px;
                    ">{title}</h2>
                    <p style="font-size: {KyloEmailStyles.FONT_SIZE_MEDIUM}; margin-bottom: 24px; color: {KyloEmailStyles.TEXT_PRIMARY}; font-weight: 500;">
                        {greeting}
                    </p>
                    {body_content}
                </div>
                {footer}
            </div>
        </body>
        </html>
        """
    
    def build_plain_text(self, title: str, greeting: str, body_content: str, additional_info: Optional[str] = None) -> str:
        divider = "=" * 60
        text = f"{divider}\n{title}\n{divider}\n\n{greeting}\n\n{body_content}\n"
        if additional_info:
            text += f"\n{additional_info}\n"
        text += f"\n{divider}\n{self.brand_name} Team"
        if self.support_email:
            text += f"\nNeed help? Contact us at {self.support_email}"
        if self.company_address:
            text += f"\n\n{self.company_address}"
        text += f"\n\n© 2024 {self.brand_name}. All rights reserved."
        return text


def create_kylo_email_template(**kwargs) -> KyloEmailTemplate:
    return KyloEmailTemplate(**kwargs)