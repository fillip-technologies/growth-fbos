"""
Communication's permission codes, as identity's catalog names them (`communication.<entity>.<action>`).

Routes are guarded with them (`require_permission` / `require_any_permission`), and services
use them for rules that also depend on the record: holders of `MAIL_ACCOUNT_MANAGE` may send
from any active account in the organization and read all sent mail logs.
"""

MAIL_ACCOUNT_MANAGE = "communication.mail_account.manage"
MAIL_SEND = "communication.mail.send"
MAIL_LOG_READ = "communication.mail_log.read"
NOTIFICATION_MANAGE = "communication.notification.manage"
ANNOUNCEMENT_POST = "communication.announcement.post"
ANNOUNCEMENT_MANAGE = "communication.announcement.manage"
