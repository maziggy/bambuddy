from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import JSON, Boolean, Date, DateTime, Float, Numeric, String, Text, false, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from backend.app.core.database import Base
from backend.app.core.encryption import decrypt_secret, encrypt_secret
from backend.app.services.equipment_costs import calculate_hourly_rate, calculate_residual_value


class PrinterIdentity(Base):
    """Shared printer registry. Operational callers select a concrete provider."""

    __tablename__ = "printers"
    __table_args__ = {"sqlite_autoincrement": True}

    id: Mapped[int] = mapped_column(primary_key=True)
    provider: Mapped[str] = mapped_column(String(20), server_default="bambu")
    __mapper_args__ = {"polymorphic_on": provider, "polymorphic_abstract": True}
    name: Mapped[str] = mapped_column(String(100))
    serial_number: Mapped[str] = mapped_column(String(50), unique=True)
    ip_address: Mapped[str] = mapped_column(String(253))
    # Access code — encrypted at rest (fernet: prefix). Use .access_code /
    # the access_code property rather than touching _access_code_enc; the
    # mapped column stays "access_code" so existing plaintext rows read
    # back transparently (lazy migration on next write).
    _access_code_enc: Mapped[str] = mapped_column("access_code", Text)
    model: Mapped[str | None] = mapped_column(String(50))
    # Keep the device-reported/internal code separate from the display model.
    # H2C-family codes O1C and O1C2 intentionally share the display name but
    # do not establish the same hardware capability (#126).
    model_code: Mapped[str | None] = mapped_column(String(20), nullable=True)
    firmware_version: Mapped[str | None] = mapped_column(String(50), nullable=True)
    location: Mapped[str | None] = mapped_column(String(100))  # Group/location name
    nozzle_count: Mapped[int] = mapped_column(default=1)  # 1 or 2, auto-detected from MQTT
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    auto_archive: Mapped[bool] = mapped_column(Boolean, default=True)
    print_hours_offset: Mapped[float] = mapped_column(Float, default=0.0)  # Baseline hours to add
    acquisition_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    acquisition_value: Mapped[Decimal | None] = mapped_column(Numeric(14, 2), nullable=True)
    service_years: Mapped[Decimal | None] = mapped_column(Numeric(8, 2), nullable=True)
    annual_hours: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), nullable=True)
    maintenance_rate: Mapped[Decimal | None] = mapped_column(Numeric(8, 6), nullable=True)
    nominal_power_watts: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), nullable=True)
    runtime_seconds: Mapped[int] = mapped_column(
        default=0
    )  # Accumulated active runtime (RUNNING state only — see #1521)
    last_runtime_update: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True
    )  # Last time runtime was updated
    # External camera configuration
    external_camera_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    external_camera_type: Mapped[str | None] = mapped_column(String(20), nullable=True)  # mjpeg, rtsp, snapshot
    external_camera_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    camera_light_auto: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    # Optional single-frame snapshot URL — when set, used for snapshot / finish-photo
    # / timelapse / plate-detect captures instead of opening the live stream and
    # skipping a warm-up frame. Bypasses MJPEG warm-up issues on sources that
    # expose a dedicated frame endpoint (e.g. go2rtc's /api/frame.jpeg). #1177.
    external_camera_snapshot_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    camera_rotation: Mapped[int] = mapped_column(default=0)  # 0, 90, 180, 270 degrees
    # Plate detection - check if build plate is empty before starting print
    plate_detection_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    # ROI for plate detection (percentages: 0.0-1.0)
    plate_detection_roi_x: Mapped[float | None] = mapped_column(Float, nullable=True)  # X start %
    plate_detection_roi_y: Mapped[float | None] = mapped_column(Float, nullable=True)  # Y start %
    plate_detection_roi_w: Mapped[float | None] = mapped_column(Float, nullable=True)  # Width %
    plate_detection_roi_h: Mapped[float | None] = mapped_column(Float, nullable=True)  # Height %
    # Queue: True after a print finishes/fails, until user acknowledges the plate is cleared.
    # Persisted so the gate survives crashes and power cycles (issue #961).
    awaiting_plate_clear: Mapped[bool] = mapped_column(Boolean, default=False)
    require_plate_clear: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    # Optional per-printer WLED preset mapping. WLED owns all visual effects.
    wled_config: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())

    # Relationships
    archives: Mapped[list["PrintArchive"]] = relationship(back_populates="printer", cascade="all, delete-orphan")
    smart_plugs: Mapped[list["SmartPlug"]] = relationship(back_populates="printer", passive_deletes="all")
    notification_providers: Mapped[list["NotificationProvider"]] = relationship(
        back_populates="printer", passive_deletes="all"
    )
    maintenance_items: Mapped[list["PrinterMaintenance"]] = relationship(
        back_populates="printer", cascade="all, delete-orphan"
    )
    kprofile_notes: Mapped[list["KProfileNote"]] = relationship(back_populates="printer", cascade="all, delete-orphan")
    ams_history: Mapped[list["AMSSensorHistory"]] = relationship(back_populates="printer", cascade="all, delete-orphan")
    sensor_history: Mapped[list["PrinterSensorHistory"]] = relationship(
        back_populates="printer", cascade="all, delete-orphan"
    )
    ha_sensors: Mapped[list["PrinterHASensor"]] = relationship(back_populates="printer", cascade="all, delete-orphan")

    @property
    def access_code(self) -> str:
        """Decrypted printer access code (legacy plaintext passes through)."""
        return decrypt_secret(self._access_code_enc) or ""

    @access_code.setter
    def access_code(self, value: str) -> None:
        """Store the access code, encrypting it at rest."""
        self._access_code_enc = encrypt_secret(value) or ""

    @property
    def residual_value(self) -> Decimal | None:
        if self.acquisition_date is None or self.acquisition_value is None or self.service_years is None:
            return None
        return calculate_residual_value(self.acquisition_value, self.acquisition_date, self.service_years)

    @property
    def hourly_rate(self) -> Decimal | None:
        if self.acquisition_value is None or self.service_years is None or self.annual_hours is None:
            return None
        return calculate_hourly_rate(
            self.acquisition_value, self.service_years, self.annual_hours, self.maintenance_rate or Decimal("0")
        )


class Printer(PrinterIdentity):
    """Bambu device used by existing MQTT, FTPS and dispatch paths."""

    __mapper_args__ = {"polymorphic_identity": "bambu"}


class MoonrakerPrinter(PrinterIdentity):
    __mapper_args__ = {"polymorphic_identity": "moonraker"}


class PrusaLinkPrinter(PrinterIdentity):
    __mapper_args__ = {"polymorphic_identity": "prusalink"}


class OctoPrintPrinter(PrinterIdentity):
    __mapper_args__ = {"polymorphic_identity": "octoprint"}


from backend.app.models.ams_history import AMSSensorHistory  # noqa: E402
from backend.app.models.archive import PrintArchive  # noqa: E402
from backend.app.models.kprofile_note import KProfileNote  # noqa: E402
from backend.app.models.maintenance import PrinterMaintenance  # noqa: E402
from backend.app.models.notification import NotificationProvider  # noqa: E402
from backend.app.models.printer_ha_sensor import PrinterHASensor  # noqa: E402
from backend.app.models.printer_sensor_history import PrinterSensorHistory  # noqa: E402
from backend.app.models.smart_plug import SmartPlug  # noqa: E402
