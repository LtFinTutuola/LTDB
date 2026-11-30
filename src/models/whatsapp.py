from datetime import datetime
from sqlalchemy import DateTime, String, func
from sqlalchemy.orm import Mapped, mapped_column

from src.models.base import Base


class WhatsAppProcessedMessage(Base):
    """Deduplication log of inbound Meta WhatsApp message IDs (`wamid`)."""

    __tablename__ = "whatsapp_processed_messages"

    wamid: Mapped[str] = mapped_column(String(128), primary_key=True)
    received_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False, index=True
    )
