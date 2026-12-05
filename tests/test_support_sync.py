"""v5.5 — تست هم‌گام‌سازی صندوق پشتیبانی بین چت ربات و مینی‌اپ (A3) + ثبت امن پاسخ ادمین.

بدون شبکه و بدون استارت ربات: دیتابیس موقت + فراخوانی مستقیم سرویس.
Run: python -m pytest tests/ -q
"""
import os
import tempfile
import unittest

from services.common import AppError


class SupportSyncTests(unittest.TestCase):
    """پیام‌های پشتیبانی از چت ربات باید در صندوق مینی‌اپ هم ثبت شوند."""

    def setUp(self):
        import settings
        self._settings = settings
        self._old_db_path = settings.DB_PATH
        self._old_notify = settings.SUPPORT_NOTIFY_ADMIN
        # ادمین/اعلان خاموش تا هیچ ارسال شبکه‌ای تلاش نشود
        settings.SUPPORT_NOTIFY_ADMIN = False
        settings.ADMIN_ID = 0
        self._tmp = tempfile.mkdtemp()
        settings.DB_PATH = os.path.join(self._tmp, "bot_data.db")
        from services import db
        self._db = db
        # بازتنظیم مسیر کش‌شده + بستن اتصال‌های تست‌های قبلی تا دیتابیس موقت فعال شود
        db._resolved_path = None
        db.close_all()
        db.migrate()
        from services import support, users
        self.support = support
        self.users = users

    def tearDown(self):
        self._db.close_all()
        self._db._resolved_path = None
        self._settings.DB_PATH = self._old_db_path
        self._settings.SUPPORT_NOTIFY_ADMIN = self._old_notify

    def _user(self, uid=1481126952):
        self.users.ensure_user({"id": uid, "first_name": "Aylin", "username": "aylin"})
        return uid

    def test_user_text_message_is_recorded(self):
        """پیام متنی کاربر از چت ربات (add_user_message با notify=False) در صندوق ثبت می‌شود."""
        uid = self._user()
        saved = self.support.add_user_message(uid, "سلام، تله‌ام کار نمی‌کند", notify=False)
        self.assertEqual(saved["from"], "user")
        self.assertEqual(saved["text"], "سلام، تله‌ام کار نمی‌کند")
        msgs = self.support.messages(uid)
        self.assertEqual([m["text"] for m in msgs], ["سلام، تله‌ام کار نمی‌کند"])
        self.assertEqual(self.support.ticket_status(uid), "open")

    def test_admin_reply_without_delivery_is_recorded(self):
        """پاسخ ادمین از چت ربات (deliver=False — ارسال خود ربات انجام شده) ثبت می‌شود."""
        uid = self._user()
        self.support.add_user_message(uid, "سوال کاربر", notify=False)
        saved = self.support.add_admin_reply(uid, "پاسخ مدیر", deliver=False)
        self.assertEqual(saved["from"], "admin")
        msgs = self.support.messages(uid)
        self.assertEqual([(m["from"], m["text"]) for m in msgs],
                         [("user", "سوال کاربر"), ("admin", "پاسخ مدیر")])
        # unread فقط پیام‌های «کاربرِ خوانده‌نشده» را می‌شمارد → فعلاً ۱
        self.assertEqual(self.support.tickets()[0]["unread"], 1)
        # وقتی ادمین تیکت را در مینی‌اپ باز می‌کند (mark_read=True) شمارنده صفر می‌شود
        self.support.messages(uid, mark_read=True)
        self.assertEqual(self.support.tickets()[0]["unread"], 0)

    def test_admin_media_reply_is_recorded(self):
        """پاسخ مدیایی ادمین (deliver=False + media_type) مثل مدیای کاربر در صندوق می‌نشیند."""
        uid = self._user()
        saved = self.support.add_admin_reply(uid, "", deliver=False, media_type="photo", file_id="F1")
        self.assertEqual(saved["media_type"], "photo")
        msgs = self.support.messages(uid)
        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0]["media_type"], "photo")

    def test_empty_text_rejected_for_text_messages(self):
        """متن خالی برای پیام متنی رد می‌شود (ولی مدیا بدون کپشن مجاز است)."""
        uid = self._user()
        with self.assertRaises(AppError):
            self.support.add_user_message(uid, "   ", notify=False)
        saved = self.support.add_user_message(uid, "", notify=False, media_type="video", file_id="F2")
        self.assertEqual(saved["media_type"], "video")

    def test_overlong_text_rejected(self):
        """متن بیش از ۲۰۰۰ کاراکتر رد می‌شود تا پیام‌های عظیم صندوق را نشکنند."""
        uid = self._user()
        with self.assertRaises(AppError):
            self.support.add_user_message(uid, "x" * 2001, notify=False)


if __name__ == "__main__":
    unittest.main()
