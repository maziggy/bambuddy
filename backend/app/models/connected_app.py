"""Connected apps: external applications that sign users in with Bambuddy.

A connected app is registered by an admin with one exact callback URL. It
signs a user in through a minimal OAuth 2.0 authorization-code flow with PKCE
(see ``api/routes/connected_apps.py``): Bambuddy hands the app a single-use,
60-second code, and the app's server swaps it for the user's identity and
permissions.

Two kinds of app (``client_type``):

- ``confidential``: a server that keeps a client secret. It gets the user's
  identity and permissions, and a Bambuddy login token only if an admin lets
  it act as the user (``can_act_as_user``).
- ``native``: an app installed on a phone or desktop, which can't keep a
  secret. It always gets a login token, since signing the user in to the app
  is its whole purpose, and the user confirms every sign-in.

A login token handed to an app never outlives the session it came from, and
it stops working when the app is disabled or deleted, or loses
``can_act_as_user``.
"""

from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Integer, String, false, func
from sqlalchemy.orm import Mapped, mapped_column

from backend.app.core.database import Base

CLIENT_TYPE_CONFIDENTIAL = "confidential"
CLIENT_TYPE_NATIVE = "native"

# The Bambuddy mobile app, seeded by a migration so users don't type a client
# ID. An admin can disable it but not delete or edit it.
BUILTIN_MOBILE_CLIENT_ID = "bambuddy-mobile"
BUILTIN_MOBILE_NAME = "Bambuddy mobile app"
BUILTIN_MOBILE_REDIRECT_URI = "bambuddy://oauth"
BUILTIN_CLIENT_IDS = frozenset({BUILTIN_MOBILE_CLIENT_ID})


class ConnectedApp(Base):
    __tablename__ = "connected_apps"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    # Public identifier the app sends on every request.
    client_id: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    # bcrypt hash; the secret itself is shown once, at creation or rotation.
    # Empty for a native app, which has no secret.
    client_secret_hash: Mapped[str] = mapped_column(String(255))
    # Codes are only ever delivered here. Compared exactly, never by prefix.
    redirect_uri: Mapped[str] = mapped_column(String(500))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    # "confidential" (a server with a secret) or "native" (no secret). Fixed
    # at registration.
    client_type: Mapped[str] = mapped_column(
        String(20), default=CLIENT_TYPE_CONFIDENTIAL, server_default="confidential"
    )
    # A confidential app also receives a login token for the user who signs in.
    # Native apps always do.
    can_act_as_user: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    created_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    @property
    def is_native(self) -> bool:
        return self.client_type == CLIENT_TYPE_NATIVE

    @property
    def builtin(self) -> bool:
        return self.client_id in BUILTIN_CLIENT_IDS

    @property
    def acts_as_user(self) -> bool:
        """Whether a sign-in hands the app a login token for the user."""
        return self.is_native or self.can_act_as_user


class ConnectedAppGrant(Base):
    """A user's consent for one app, so the consent screen is shown only once.

    Deleting the app or the user removes the grant, and so does the user
    revoking the app's access; the next sign-in asks again. So does letting
    the app act as the user. Native apps never get a
    grant: any app on a phone can claim their callback scheme, so the user
    confirms every sign-in.
    """

    __tablename__ = "connected_app_grants"
    __table_args__ = (Index("uq_connected_app_grants_app_user", "app_id", "user_id", unique=True),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    app_id: Mapped[int] = mapped_column(ForeignKey("connected_apps.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    granted_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
