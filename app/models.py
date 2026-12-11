from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Table,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base
from .utils import utcnow

# --------------------------------------------------------------------------- #
# Статусы (строки, чтобы было удобно смотреть в SQLite)
# --------------------------------------------------------------------------- #

ACCOUNT_DISCONNECTED = "disconnected"
ACCOUNT_CONNECTING = "connecting"
ACCOUNT_CODE = "code"
ACCOUNT_PASSWORD = "password"
ACCOUNT_CONNECTED = "connected"
ACCOUNT_ERROR = "error"

LEAD_NEW = "new"
LEAD_IN_WORK = "in_work"
LEAD_REPLIED = "replied"
LEAD_OPTED_OUT = "opted_out"
LEAD_FAILED = "failed"

CAMPAIGN_DRAFT = "draft"
CAMPAIGN_ACTIVE = "active"
CAMPAIGN_PAUSED = "paused"
CAMPAIGN_DONE = "done"

ENROLL_PENDING = "pending"
ENROLL_SENDING = "sending"
ENROLL_DONE = "done"
ENROLL_STOPPED = "stopped"
ENROLL_REPLIED = "replied"
ENROLL_OPTED_OUT = "opted_out"
ENROLL_FAILED = "failed"

DIALOG_AWAITING_SITE = "awaiting_site"
DIALOG_NEGOTIATING = "negotiating"
DIALOG_PAYMENT = "payment"
DIALOG_AWAITING_AMOUNT = "awaiting_amount"
DIALOG_AWAITING_WALLET = "awaiting_wallet"
DIALOG_OPERATOR = "operator"
DIALOG_SKIPPED = "skipped"

# Направление диалога: обычная кампания работает как покупатель, а ответы
# на объявления в группах ведутся от лица продавца.
DIALOG_MODE_BUYER = "buyer"
DIALOG_MODE_GROUP_SELLER = "group_seller"

# Прогон парсера: от «черновика» до завершённого обхода.
PARSE_DRAFT = "draft"
PARSE_RUNNING = "running"
PARSE_DONE = "done"
PARSE_STOPPED = "stopped"
PARSE_ERROR = "error"

# Найденный чат: оценён ИИ и ждёт решения либо уже отобран.
CHAT_PENDING = "pending"
CHAT_APPROVED = "approved"
CHAT_REJECTED = "rejected"
CHAT_SENT = "sent"

# Рассылка по группам.
GROUP_DRAFT = "draft"
GROUP_ACTIVE = "active"
GROUP_PAUSED = "paused"
GROUP_DONE = "done"

GROUP_SEND_PENDING = "pending"
GROUP_SEND_SENT = "sent"
GROUP_SEND_FAILED = "failed"
GROUP_SEND_SKIPPED = "skipped"

# Шаблоны, которые миксуются в шаге рассылки: на каждое сообщение
# выбирается случайный, чтобы не отправлять один и тот же текст подряд.
campaign_step_templates = Table(
    "campaign_step_templates",
    Base.metadata,
    Column(
        "step_id",
        ForeignKey("campaign_steps.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    Column(
        "template_id",
        ForeignKey("templates.id", ondelete="CASCADE"),
        primary_key=True,
    ),
)


class Account(Base):
    """Telegram-аккаунт (юзербот), через который идёт рассылка."""

    __tablename__ = "accounts"

    id: Mapped[int] = mapped_column(primary_key=True)
    label: Mapped[str] = mapped_column(String(120))
    phone: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # api_id/api_hash можно задать в панели; env — значения по умолчанию.
    api_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    api_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    proxy_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    status: Mapped[str] = mapped_column(String(32), default=ACCOUNT_DISCONNECTED)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    daily_limit: Mapped[int] = mapped_column(Integer, default=40)
    # Поведение в Telegram: держать «в сети» и читать входящие.
    online_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    read_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    # Какие категории удалять автоочисткой.
    cleanup_flags: Mapped[str] = mapped_column(Text, default="")
    cleanup_status: Mapped[str | None] = mapped_column(String(24), nullable=True)
    cleanup_report: Mapped[str | None] = mapped_column(Text, nullable=True)
    cleanup_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # Пак-«личность», применённый к аккаунту.
    profile_pack_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    profile_applied_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # Откуда пришла сессия: session / tdata / code.
    session_format: Mapped[str] = mapped_column(String(16), default="code")
    imported_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    campaigns: Mapped[list["Campaign"]] = relationship(back_populates="account")


class ProfilePack(Base):
    """Пак-личность: один человек, несколько фото, данные профиля."""

    __tablename__ = "profile_packs"

    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(160), default="Без названия")
    first_name: Mapped[str | None] = mapped_column(String(80), nullable=True)
    last_name: Mapped[str | None] = mapped_column(String(80), nullable=True)
    username: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Язык, на котором ИИ пишет bio/подпись и придумывает имя.
    language: Mapped[str] = mapped_column(String(8), default="en")
    bio: Mapped[str | None] = mapped_column(Text, nullable=True)
    story_caption: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Оценка гармонии профиля от ИИ.
    ai_score: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ai_verdict: Mapped[str | None] = mapped_column(Text, nullable=True)
    ai_issues: Mapped[str | None] = mapped_column(Text, nullable=True)
    ai_checked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # Куда уже применён пак (один человек — один аккаунт).
    account_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    applied_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    photos: Mapped[list["ProfilePhoto"]] = relationship(
        back_populates="pack",
        cascade="all, delete-orphan",
        order_by="ProfilePhoto.position",
        lazy="selectin",
    )

    @property
    def profile_photos(self) -> list["ProfilePhoto"]:
        """Фото для аватара и галереи профиля."""
        return [
            photo
            for photo in self.photos
            if (getattr(photo, "kind", None) or "profile") != "story"
        ]

    @property
    def story_photos(self) -> list["ProfilePhoto"]:
        """Отдельный набор фото для историй."""
        return [
            photo
            for photo in self.photos
            if getattr(photo, "kind", None) == "story"
        ]


class ProfilePhoto(Base):
    __tablename__ = "profile_photos"

    id: Mapped[int] = mapped_column(primary_key=True)
    pack_id: Mapped[int] = mapped_column(
        ForeignKey("profile_packs.id", ondelete="CASCADE"), index=True
    )
    filename: Mapped[str] = mapped_column(String(200))
    # profile — аватар/галерея, story — отдельные фото для историй.
    kind: Mapped[str] = mapped_column(String(16), default="profile", index=True)
    position: Mapped[int] = mapped_column(Integer, default=0)
    is_main: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    pack: Mapped[ProfilePack] = relationship(back_populates="photos")


class Lead(Base):
    __tablename__ = "leads"

    id: Mapped[int] = mapped_column(primary_key=True)
    phone: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    source: Mapped[str | None] = mapped_column(String(120), nullable=True)
    status: Mapped[str] = mapped_column(String(32), default=LEAD_NEW, index=True)

    # Заполняется «само», когда человек сам написал в Telegram: так карточка
    # лида обзаводится ником и внутренним id, без всякой сверки номеров.
    tg_user_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True, index=True)
    tg_access_hash: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # Telegram access_hash действителен только для получившего его аккаунта.
    tg_access_account_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    tg_username: Mapped[str | None] = mapped_column(String(120), nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)

    enrollments: Mapped[list["Enrollment"]] = relationship(
        back_populates="lead", cascade="all, delete-orphan"
    )


class Template(Base):
    __tablename__ = "templates"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120))
    body: Mapped[str] = mapped_column(Text)
    # Пояснение владельца для ИИ: смысл оффера и факты, которые не помещаются
    # в короткий текст сообщения.
    ai_context: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Campaign(Base):
    __tablename__ = "campaigns"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    account_id: Mapped[int | None] = mapped_column(
        ForeignKey("accounts.id", ondelete="SET NULL"), nullable=True
    )
    status: Mapped[str] = mapped_column(String(32), default=CAMPAIGN_DRAFT, index=True)
    window_start: Mapped[str] = mapped_column(String(5), default="09:00")
    window_end: Mapped[str] = mapped_column(String(5), default="21:00")
    daily_limit: Mapped[int] = mapped_column(Integer, default=50)
    jitter_min: Mapped[int] = mapped_column(Integer, default=30)
    jitter_max: Mapped[int] = mapped_column(Integer, default=120)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    account: Mapped[Account | None] = relationship(back_populates="campaigns")
    steps: Mapped[list["CampaignStep"]] = relationship(
        back_populates="campaign",
        cascade="all, delete-orphan",
        order_by="CampaignStep.position",
    )
    enrollments: Mapped[list["Enrollment"]] = relationship(
        back_populates="campaign", cascade="all, delete-orphan"
    )


class CampaignStep(Base):
    __tablename__ = "campaign_steps"

    id: Mapped[int] = mapped_column(primary_key=True)
    campaign_id: Mapped[int] = mapped_column(
        ForeignKey("campaigns.id", ondelete="CASCADE"), index=True
    )
    position: Mapped[int] = mapped_column(Integer)
    delay_minutes: Mapped[int] = mapped_column(Integer, default=0)
    template_id: Mapped[int] = mapped_column(ForeignKey("templates.id"))

    campaign: Mapped[Campaign] = relationship(back_populates="steps")
    template: Mapped[Template] = relationship()
    mix_templates: Mapped[list["Template"]] = relationship(
        secondary=campaign_step_templates,
        order_by="Template.id",
    )


class Enrollment(Base):
    __tablename__ = "enrollments"
    __table_args__ = (UniqueConstraint("campaign_id", "lead_id", name="uq_enrollment"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    campaign_id: Mapped[int] = mapped_column(
        ForeignKey("campaigns.id", ondelete="CASCADE"), index=True
    )
    lead_id: Mapped[int] = mapped_column(
        ForeignKey("leads.id", ondelete="CASCADE"), index=True
    )
    status: Mapped[str] = mapped_column(String(32), default=ENROLL_PENDING, index=True)
    current_step: Mapped[int] = mapped_column(Integer, default=1)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    # Аккаунт, через который уйдёт сообщение. Распределяется при запуске шага.
    account_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    # Выбранные для этой очереди аккаунты. NULL у старых зачислений
    # сохраняет прежний fallback на все подключённые аккаунты.
    account_ids_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    next_run_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, index=True
    )
    stopped_reason: Mapped[str | None] = mapped_column(String(200), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    campaign: Mapped[Campaign] = relationship(back_populates="enrollments")
    lead: Mapped[Lead] = relationship(back_populates="enrollments")


class OutboundMessage(Base):
    __tablename__ = "outbound_messages"

    id: Mapped[int] = mapped_column(primary_key=True)
    enrollment_id: Mapped[int | None] = mapped_column(
        ForeignKey("enrollments.id", ondelete="SET NULL"), nullable=True
    )
    campaign_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    lead_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    account_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    template_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    step_position: Mapped[int | None] = mapped_column(Integer, nullable=True)
    body: Mapped[str] = mapped_column(Text)
    ai_context: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="sent", index=True)
    tg_message_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True, index=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    read_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class Reply(Base):
    __tablename__ = "replies"

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    lead_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    phone: Mapped[str] = mapped_column(String(32), index=True)
    name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    text: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class DialogState(Base):
    __tablename__ = "dialog_states"

    id: Mapped[int] = mapped_column(primary_key=True)
    lead_id: Mapped[int] = mapped_column(
        ForeignKey("leads.id", ondelete="CASCADE"), unique=True, index=True
    )
    account_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    dialog_mode: Mapped[str] = mapped_column(
        String(20), default=DIALOG_MODE_BUYER, index=True
    )
    group_outreach_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    group_chat_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    group_title: Mapped[str | None] = mapped_column(String(300), nullable=True)
    stage: Mapped[str] = mapped_column(
        String(32), default=DIALOG_AWAITING_SITE, index=True
    )
    site_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    # Карточка лида и переписка — JSON-строки: схема меняется чаще, чем БД.
    card_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    transcript_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    lang: Mapped[str | None] = mapped_column(String(16), nullable=True)
    site_attempts: Mapped[int] = mapped_column(Integer, default=0)
    # Сколько раз ИИ переспросил реквизиты и сколько вежливых
    # автоответов («свяжемся с вами») он уже пережил.
    wallet_attempts: Mapped[int] = mapped_column(Integer, default=0)
    ack_nudges: Mapped[int] = mapped_column(Integer, default=0)
    wallet_network: Mapped[str | None] = mapped_column(String(32), nullable=True)
    wallet_address: Mapped[str | None] = mapped_column(String(200), nullable=True)
    wallet_amount: Mapped[str | None] = mapped_column(String(64), nullable=True)
    wallet_ok: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    wallet_balance: Mapped[str | None] = mapped_column(String(200), nullable=True)
    ai_messages: Mapped[int] = mapped_column(Integer, default=0)
    # Telegram-чат оператора, который забрал диалог. NULL — диалог у ИИ.
    operator_chat_id: Mapped[int | None] = mapped_column(
        BigInteger, nullable=True, index=True
    )
    skip_reason: Mapped[str | None] = mapped_column(String(200), nullable=True)
    # Шаблон, с которым пришёл лид: он задаёт и язык, и суть оффера.
    # Храним и id, и текст на момент отправки — шаблон могли отредактировать.
    template_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    template_body: Mapped[str | None] = mapped_column(Text, nullable=True)
    template_ai_context: Mapped[str | None] = mapped_column(Text, nullable=True)
    template_lang: Mapped[str | None] = mapped_column(String(16), nullable=True)
    last_ai_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, onupdate=utcnow
    )


class EventLog(Base):
    __tablename__ = "events"

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(40), index=True)
    message: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class AiTestChat(Base):
    """Изолированная переписка симулятора, без реального лида или аккаунта."""

    __tablename__ = "ai_test_chats"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    title: Mapped[str] = mapped_column(String(160))
    template_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    body: Mapped[str] = mapped_column(Text)
    ai_context: Mapped[str] = mapped_column(Text, default="")
    lang: Mapped[str] = mapped_column(String(16), default="")
    dialog_mode: Mapped[str] = mapped_column(String(20), default=DIALOG_MODE_GROUP_SELLER)
    state_json: Mapped[str] = mapped_column(Text)
    history_json: Mapped[str] = mapped_column(Text)
    revision: Mapped[int] = mapped_column(Integer, default=0)
    last_request_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_request_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    busy_token: Mapped[str | None] = mapped_column(String(36), nullable=True)
    busy_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Setting(Base):
    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(String(80), primary_key=True)
    value: Mapped[str] = mapped_column(Text)


class ParseJob(Base):
    """Задание парсера: ключевые слова и накопленный результат обхода."""

    __tablename__ = "parse_jobs"

    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(160), default="")
    keywords: Mapped[str] = mapped_column(Text, default="")
    negatives: Mapped[str] = mapped_column(Text, default="")
    # Отдельный аккаунт-парсер: он только ищет и читает, ничего не пишет.
    account_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    status: Mapped[str] = mapped_column(String(16), default="draft", index=True)

    target_chats: Mapped[int] = mapped_column(Integer, default=30)
    min_score: Mapped[int] = mapped_column(Integer, default=45)
    # Сколько связанных переформулировок ИИ разрешено, если по ключу пусто.
    max_rewrites: Mapped[int] = mapped_column(Integer, default=3)
    search_limit: Mapped[int] = mapped_column(Integer, default=40)
    sample_size: Mapped[int] = mapped_column(Integer, default=60)
    max_inactive_days: Mapped[int] = mapped_column(Integer, default=7)
    min_recent_messages: Mapped[int] = mapped_column(Integer, default=5)
    min_unique_authors: Mapped[int] = mapped_column(Integer, default=3)
    exclude_official: Mapped[bool] = mapped_column(Boolean, default=True)

    # Накопленный счётчик по прогону.
    found_total: Mapped[int] = mapped_column(Integer, default=0)
    saved_total: Mapped[int] = mapped_column(Integer, default=0)
    rewritten_json: Mapped[str] = mapped_column(Text, default="")
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    chats: Mapped[list["ParsedChat"]] = relationship(
        back_populates="job", cascade="all, delete-orphan"
    )


class ParsedChat(Base):
    """Группа или канал, найденный парсером и оценённый ИИ."""

    __tablename__ = "parsed_chats"

    id: Mapped[int] = mapped_column(primary_key=True)
    source: Mapped[str] = mapped_column(String(16), default="parser", index=True)
    job_id: Mapped[int | None] = mapped_column(
        ForeignKey("parse_jobs.id", ondelete="SET NULL"), nullable=True, index=True
    )
    account_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)

    chat_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True, index=True)
    access_hash: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    title: Mapped[str] = mapped_column(String(300), default="")
    username: Mapped[str | None] = mapped_column(String(160), nullable=True)
    kind: Mapped[str] = mapped_column(String(16), default="group", index=True)
    members: Mapped[int] = mapped_column(Integer, default=0)
    about: Mapped[str | None] = mapped_column(Text, nullable=True)
    matched_keyword: Mapped[str | None] = mapped_column(String(160), nullable=True)

    # Проверенные текстовые сообщения людей в просмотренной выборке.
    last_activity_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    recent_messages: Mapped[int] = mapped_column(Integer, default=0)
    unique_authors: Mapped[int] = mapped_column(Integer, default=0)

    # Результат оценки ИИ.
    lang: Mapped[str | None] = mapped_column(String(16), nullable=True, index=True)
    topic: Mapped[str | None] = mapped_column(String(160), nullable=True)
    score: Mapped[int] = mapped_column(Integer, default=0, index=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    sample: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Только чаты, куда технически можно писать (не broadcast-канал).
    can_write: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    joined: Mapped[bool] = mapped_column(Boolean, default=False)
    joined_by: Mapped[int | None] = mapped_column(Integer, nullable=True)

    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    send_count: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)

    job: Mapped["ParseJob | None"] = relationship(back_populates="chats")


class TemplateVersion(Base):
    """Ручной перевод шаблона на конкретный язык."""

    __tablename__ = "template_versions"
    __table_args__ = (
        UniqueConstraint("template_id", "lang", name="uq_template_lang"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    template_id: Mapped[int] = mapped_column(
        ForeignKey("templates.id", ondelete="CASCADE"), index=True
    )
    lang: Mapped[str] = mapped_column(String(16), index=True)
    body: Mapped[str] = mapped_column(Text)
    # auto — перевод сделан ИИ и закэширован, manual — написан человеком.
    source: Mapped[str] = mapped_column(String(12), default="manual")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class GroupOutreach(Base):
    """Рассылка по найденным группам с интервалом и подбором языка."""

    __tablename__ = "group_outreaches"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200), default="")
    account_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    template_id: Mapped[int | None] = mapped_column(
        ForeignKey("templates.id", ondelete="SET NULL"), nullable=True
    )
    status: Mapped[str] = mapped_column(String(16), default="draft", index=True)

    min_score: Mapped[int] = mapped_column(Integer, default=45)
    # Пусто — любой язык чата.
    langs: Mapped[str] = mapped_column(Text, default="")
    interval_min: Mapped[int] = mapped_column(Integer, default=120)
    interval_max: Mapped[int] = mapped_column(Integer, default=300)
    daily_limit: Mapped[int] = mapped_column(Integer, default=40)
    # Вступать в группу перед отправкой нельзя без согласия — по умолчанию да.
    auto_join: Mapped[bool] = mapped_column(Boolean, default=True)
    translate_fallback: Mapped[bool] = mapped_column(Boolean, default=True)

    sent_total: Mapped[int] = mapped_column(Integer, default=0)
    failed_total: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    template: Mapped["Template | None"] = relationship()


class GroupSendLog(Base):
    __tablename__ = "group_send_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    outreach_id: Mapped[int | None] = mapped_column(
        ForeignKey("group_outreaches.id", ondelete="CASCADE"), nullable=True, index=True
    )
    chat_pk: Mapped[int | None] = mapped_column(
        ForeignKey("parsed_chats.id", ondelete="SET NULL"), nullable=True, index=True
    )
    chat_title: Mapped[str] = mapped_column(String(300), default="")
    account_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    lang: Mapped[str | None] = mapped_column(String(16), nullable=True)
    body: Mapped[str] = mapped_column(Text, default="")
    ai_context: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
