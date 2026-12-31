from datetime import datetime

from sqlalchemy import JSON, Boolean, DateTime, Float, Integer, String, false, func, true
from sqlalchemy.orm import Mapped, mapped_column, relationship

from backend.app.core.database import Base


class Printer(Base):
    __tablename__ = "printers"
    # SQLite would give a freed id to the next row; see core/database AUTOINCREMENT_TABLES
    __table_args__ = {"sqlite_autoincrement": True}

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    serial_number: Mapped[str] = mapped_column(String(50), unique=True)
    ip_address: Mapped[str] = mapped_column(String(253))
    access_code: Mapped[str] = mapped_column(String(20))
    model: Mapped[str | None] = mapped_column(String(50))
    location: Mapped[str | None] = mapped_column(String(100))  # Group/location name
    nozzle_count: Mapped[int] = mapped_column(default=1)  # 1 or 2, auto-detected from MQTT
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    # Why the printer is in maintenance mode (#3800). NULL whenever is_active is set.
    maintenance_reason: Mapped[str | None] = mapped_column(String(200), nullable=True)
    auto_archive: Mapped[bool] = mapped_column(Boolean, default=True)
    print_hours_offset: Mapped[float] = mapped_column(Float, default=0.0)  # Baseline hours to add
    # What an hour of printing costs in wear on this machine (#694). Empty or 0
    # leaves wear cost off for the printer.
    wear_cost_per_hour: Mapped[float | None] = mapped_column(Float, nullable=True)
    # The hourly wear rate for the abrasive share of a run's filament (#3911).
    # Empty: the normal rate covers abrasive filament too.
    abrasive_wear_cost_per_hour: Mapped[float | None] = mapped_column(Float, nullable=True)
    # Place in the order "Any model" jobs pick printers when Settings > Queue >
    # printer order is "priority" (#2915): lowest first, empty last, ties by id.
    dispatch_priority: Mapped[int | None] = mapped_column(Integer, nullable=True)
    runtime_seconds: Mapped[int] = mapped_column(
        default=0
    )  # Accumulated active runtime (RUNNING state only — see #1521)
    last_runtime_update: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True
    )  # Last time runtime was updated
    # Prints that ran on this printer and the grams of filament they used,
    # counted up as each one ends, whatever its outcome (#3086). Maintenance
    # counts from them like print hours from runtime_seconds: deleting print
    # log rows does not take a print back.
    print_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    filament_grams_total: Mapped[float] = mapped_column(Float, nullable=False, default=0.0, server_default="0")
    # External camera configuration
    external_camera_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    external_camera_type: Mapped[str | None] = mapped_column(String(20), nullable=True)  # mjpeg, rtsp, snapshot
    external_camera_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    # Optional single-frame snapshot URL — when set, used for snapshot / finish-photo
    # / timelapse / plate-detect captures instead of opening the live stream and
    # skipping a warm-up frame. Bypasses MJPEG warm-up issues on sources that
    # expose a dedicated frame endpoint (e.g. go2rtc's /api/frame.jpeg). #1177.
    external_camera_snapshot_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    camera_rotation: Mapped[int] = mapped_column(default=0)  # 0, 90, 180, 270 degrees
    # Picked for the chamber light while the camera is in use (#1655). Only
    # counts when the app setting camera_light_mode is "selected".
    camera_light_auto: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    # The camera AI failure detection reads on a printer with two (#3870):
    # "chamber" (also None) or "birdseye". Detection never switches to it; only
    # the opt-in below does.
    detection_camera: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # Opt-in: keep detection_camera live during prints (#3870). Switches to it
    # at print start, and back to it when the other camera has been live for a
    # minute with nobody watching in Bambuddy (services/detection_camera_keeper).
    # The name is from when it only did the first.
    detection_camera_at_print_start: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    # Plate detection - check if build plate is empty before starting print
    plate_detection_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    # ROI for plate detection (percentages: 0.0-1.0)
    plate_detection_roi_x: Mapped[float | None] = mapped_column(Float, nullable=True)  # X start %
    plate_detection_roi_y: Mapped[float | None] = mapped_column(Float, nullable=True)  # Y start %
    plate_detection_roi_w: Mapped[float | None] = mapped_column(Float, nullable=True)  # Width %
    plate_detection_roi_h: Mapped[float | None] = mapped_column(Float, nullable=True)  # Height %
    # The four columns above are the chamber camera's area (the only one on a
    # single-camera printer); BirdsEye sees the plate from elsewhere, so it has
    # its own {x, y, w, h} (#3870).
    plate_detection_roi_birdseye: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # Queue: True after a print finishes/fails, until user acknowledges the plate is cleared.
    # Persisted so the gate survives crashes and power cycles (issue #961).
    awaiting_plate_clear: Mapped[bool] = mapped_column(Boolean, default=False)
    # Overrides the app setting require_plate_clear for this printer (#2860):
    # True/False gates it or not, null follows the setting.
    require_plate_clear: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    # Plate changer capacity (#3575): NULL capacity = no plate changer counting.
    # plates_remaining counts down per print the printer clears itself and is
    # reset to plate_capacity when the changer is refilled and its bin emptied.
    plate_capacity: Mapped[int | None] = mapped_column(Integer, nullable=True)
    plates_remaining: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Show the plate count on the printer card (#3575); an empty changer shows regardless.
    plate_changer_show_count: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    # Optional per-printer WLED preset mapping. WLED owns all visual effects.
    wled_config: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())

    # Relationships
    archives: Mapped[list["PrintArchive"]] = relationship(back_populates="printer", cascade="all, delete-orphan")
    # Deleted with the printer, as providers: unassigned plugs are everyone's.
    smart_plugs: Mapped[list["SmartPlug"]] = relationship(back_populates="printer", cascade="all, delete-orphan")
    # Deleted with the printer: setting their printer_id to NULL (the default)
    # would make them providers for all printers.
    notification_providers: Mapped[list["NotificationProvider"]] = relationship(
        back_populates="printer", cascade="all, delete-orphan"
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


from backend.app.models.ams_history import AMSSensorHistory  # noqa: E402
from backend.app.models.archive import PrintArchive  # noqa: E402
from backend.app.models.kprofile_note import KProfileNote  # noqa: E402
from backend.app.models.maintenance import PrinterMaintenance  # noqa: E402
from backend.app.models.notification import NotificationProvider  # noqa: E402
from backend.app.models.printer_ha_sensor import PrinterHASensor  # noqa: E402
from backend.app.models.printer_sensor_history import PrinterSensorHistory  # noqa: E402
from backend.app.models.smart_plug import SmartPlug  # noqa: E402
