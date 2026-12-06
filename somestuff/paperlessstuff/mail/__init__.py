"""Mail intake of paperless-hook.

* :mod:`somestuff.paperlessstuff.mail.parse` — pure MIME parsing: attachment selection like
  Paperless-ngx, decoded file names, sender, recipients.
* :mod:`somestuff.paperlessstuff.mail.intake` — IMAP loop (IDLE or polling), upload via
  ``post_document``, consume task, move by outcome.
"""

from somestuff.paperlessstuff.mail.intake import ImapCredentials, MailIntake
from somestuff.paperlessstuff.mail.parse import Attachment, MailInfo, parse_mail

__all__ = ["Attachment", "ImapCredentials", "MailInfo", "MailIntake", "parse_mail"]
