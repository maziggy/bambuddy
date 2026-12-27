"""Milestone email tests. No network or printer required."""

from email import message_from_string, policy
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from backend.app.services.notification_service import NotificationService


class TestMilestoneSnapshots(IsolatedAsyncioTestCase):
    async def test_milestone_messages(self):
        service = NotificationService()
        jpeg = b"\xff\xd8snapshot\xff\xd9"
        url = "https://example.org/photo?a=1&b=2"
        config = {
            "smtp_server": "mail.smtp2go.com",
            "smtp_port": 2525,
            "security": "starttls",
            "auth_enabled": "false",
            "from_email": "sender@example.org",
            "to_email": "recipient@example.org",
        }
        for event in ("first_layer_complete", "print_progress", "print_complete", "print_start", "print_failed"):
            for mode in ("normal", "disabled", "excluded", "missing", "placed"):
                if mode == "placed" and event not in {"print_complete", "print_failed"}:
                    continue
                with self.subTest(event=event, mode=mode), patch("smtplib.SMTP") as smtp:
                    provider = SimpleNamespace(
                        provider_type="email",
                        config=config,
                        attach_photo=mode != "disabled",
                        photo_skip_events=[event] if mode == "excluded" else [],
                    )
                    body = "Part <A>" + (f" {url} end" if mode == "placed" else "")
                    ok, reason = await service._send_to_provider(
                        provider,
                        "Print",
                        body,
                        event_type=event,
                        image_data=None if mode == "missing" else jpeg,
                        variables={"finish_photo_url": url} if mode == "placed" else {},
                        bypass_quiet_hours=True,
                    )
                    self.assertTrue(ok, reason)
                    smtp.return_value.starttls.assert_called_once()
                    smtp.return_value.sendmail.assert_called_once()
                    msg = message_from_string(smtp.return_value.sendmail.call_args.args[2], policy=policy.default)
                    self.assertEqual(msg.get_body(("plain",)).get_content().strip(), body)
                    images = [p for p in msg.walk() if p.get_content_type() == "image/jpeg"]
                    expected = mode == "placed" or (mode == "normal" and event not in {"print_start", "print_failed"})
                    self.assertEqual(len(images), int(expected))
                    if expected:
                        self.assertEqual(images[0].get_payload(decode=True), jpeg)
                        html_part = msg.get_body(("html",)).get_content()
                        self.assertIn("Part &lt;A&gt;", html_part)
                        cid = images[0]["Content-ID"].strip("<>")
                        self.assertEqual(html_part.count(f"cid:{cid}"), 1)
                        if mode == "placed":
                            self.assertLess(html_part.index("cid:"), html_part.index(" end"))
