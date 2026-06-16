# apps/users/services/email/templates/chatbot_created.py
from ..base_email_service import BaseEmailService
from ..base_email_template import KyloEmailComponents, KyloEmailStyles


CHATBOT_NEXT_STEPS = [
    "Upload documents to train your chatbot",
    "Customize the appearance and responses",
    "Test the chatbot in the preview",
    "Get the embed code and add it to your website",
]


class ChatbotCreatedEmail(BaseEmailService):

    def send(self, email: str, full_name: str, chatbot_name: str, chatbot_url: str) -> bool:
        name = full_name or "there"

        body = f"""
            <p style="font-size: {KyloEmailStyles.FONT_SIZE_MEDIUM}; margin-bottom: 20px; color: {KyloEmailStyles.TEXT_PRIMARY}; line-height: 1.6;">
                Congratulations! Your new chatbot <strong>"{chatbot_name}"</strong> has been created successfully. 🎉
            </p>
            {KyloEmailComponents.card("Next Steps", "Here's what to do next:", icon="📋")}
            {KyloEmailComponents.feature_list(CHATBOT_NEXT_STEPS)}
            {KyloEmailComponents.button("Configure Your Chatbot", chatbot_url, style="primary")}
            {KyloEmailComponents.divider()}
            {KyloEmailComponents.info_box("💡 Pro Tip: The more documents you upload, the smarter your chatbot becomes!", style="info")}
        """

        html = self.template.build_html(
            title="Your chatbot is ready!",
            greeting=f"Hi {name}! 👋",
            body_content=body,
            preheader=f"Your chatbot '{chatbot_name}' has been created",
        )
        text = self.template.build_plain_text(
            title="Your chatbot is ready!",
            greeting=f"Hi {name}!",
            body_content=f"""
Your new chatbot "{chatbot_name}" has been created successfully!

Next steps:
✓ Upload documents to train your chatbot
✓ Customize the appearance and responses
✓ Test the chatbot in the preview
✓ Get the embed code and add it to your website

Configure your chatbot: {chatbot_url}

Pro Tip: The more documents you upload, the smarter your chatbot becomes!
            """,
        )
        return self._send(f"Your chatbot '{chatbot_name}' is ready! 🤖", email, html, text)