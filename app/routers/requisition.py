
from datetime import date, datetime
from decimal import Decimal
from typing import Literal
from types import SimpleNamespace

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth.dependencies import get_current_user
from app.database import get_db
from app.models.requisition import Requisition
from app.models.user import User
from app.mailer import queue_notification_emails


router = APIRouter(prefix="/requisitions", tags=["requisitions"])

PaymentMethod = Literal["Cash", "M-Pesa", "Bank Transfer", "Cheque"]
Status = Literal["pending", "approved", "rejected"]


def _get_role(user) -> str:
    role = getattr(user, "role", "")
    return str(getattr(role, "value", role)).lower()


def _is_admin(user) -> bool:
    return _get_role(user) in {"superadmin", "admin"}


def require_admin(user=Depends(get_current_user)):
    if not _is_admin(user):
        raise HTTPException(
            status_code=403,
            detail="Only admins can do this.",
        )
    return user


def get_requisition_reviewers(db: Session) -> list[User]:
    users = db.query(User).all()

    reviewers = []

    for user in users:
        if not getattr(user, "is_active", True):
            continue

        if _is_admin(user):
            reviewers.append(user)

    return reviewers


# --------------------------------------------------------------- schemas ----

class RequisitionCreate(BaseModel):
    name: str = Field(min_length=2, max_length=120)
    email: str = Field(min_length=5, max_length=120)
    contact_number: str = Field(min_length=7, max_length=30)
    department: str = Field(min_length=2, max_length=80)
    purpose: str = Field(min_length=5, max_length=200)
    payment_method: PaymentMethod
    account_number: str | None = Field(default=None, max_length=60)
    amount: Decimal = Field(gt=0, max_digits=12, decimal_places=2)


class RequisitionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    number: str
    name: str
    email: str
    contact_number: str
    department: str
    purpose: str
    payment_method: str
    account_number: str | None
    amount: Decimal
    status: Status
    reviewed_by: str | None
    reviewed_on: date | None
    created_at: datetime


class ReviewIn(BaseModel):
    status: Literal["approved", "rejected"]


# ---------------------------------------------------------------- helpers ----

def _next_number(db: Session) -> str:
    prefix = f"REQ-{date.today().year}-"

    count = db.scalar(
        select(func.count())
        .select_from(Requisition)
        .where(Requisition.number.like(f"{prefix}%"))
    )

    return f"{prefix}{(count or 0) + 1:04d}"


# ----------------------------------------------------------------- routes ----

@router.post("", response_model=RequisitionOut, status_code=201)
def create_requisition(
    payload: RequisitionCreate,
    background_tasks: BackgroundTasks,
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    data = payload.model_dump()

    if payload.payment_method == "Cash":
        data["account_number"] = None

    for _ in range(3):
        item = Requisition(
            number=_next_number(db),
            requester_id=user.id,
            **data,
        )

        db.add(item)

        try:
            db.commit()
            db.refresh(item)

            # Email active admins and superadmins.
            reviewers = get_requisition_reviewers(db)

            queue_notification_emails(
                background_tasks=background_tasks,
                recipients=reviewers,
                title="New requisition submitted",
                message=(
                    f"A new requisition ({item.number}) has been submitted "
                    f"by {item.name} from {item.department}. "
                    f"Amount: KSh {item.amount}. "
                    "Please log in to the system to review it."
                ),
            )

            return item

        except IntegrityError:
            db.rollback()

    raise HTTPException(
        status_code=409,
        detail="Couldn't generate a requisition number. Try again.",
    )


@router.get("/mine", response_model=list[RequisitionOut])
def my_requisitions(
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    stmt = select(Requisition).where(
        Requisition.requester_id == user.id
    )

    return db.scalars(
        stmt.order_by(Requisition.id.desc())
    ).all()


@router.get("/summary")
def summary(
    year: int | None = Query(default=None, ge=2020, le=2100),
    admin=Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Counts by status, plus approved totals per month."""

    year = year or date.today().year

    counts = dict(
        db.execute(
            select(Requisition.status, func.count())
            .group_by(Requisition.status)
        ).all()
    )

    start_date = date(year, 1, 1)
    end_date = date(year + 1, 1, 1)

    rows = db.execute(
        select(Requisition.reviewed_on, Requisition.amount)
        .where(
            Requisition.status == "approved",
            Requisition.reviewed_on >= start_date,
            Requisition.reviewed_on < end_date,
            Requisition.reviewed_on.is_not(None),
        )
        .order_by(Requisition.reviewed_on)
    ).all()

    monthly_totals = {}

    for reviewed_on, amount in rows:
        month = reviewed_on.strftime("%Y-%m")

        monthly_totals[month] = (
            monthly_totals.get(month, Decimal("0"))
            + Decimal(str(amount or 0))
        )

    approved_total = db.scalar(
        select(
            func.coalesce(
                func.sum(Requisition.amount),
                0,
            )
        ).where(Requisition.status == "approved")
    )

    return {
        "pending": counts.get("pending", 0),
        "approved": counts.get("approved", 0),
        "rejected": counts.get("rejected", 0),
        "approved_total": float(approved_total or 0),
        "by_month": [
            {
                "month": month,
                "total": float(total),
            }
            for month, total in sorted(monthly_totals.items())
        ],
    }


@router.get("", response_model=list[RequisitionOut])
def list_requisitions(
    status: Status | None = None,
    admin=Depends(require_admin),
    db: Session = Depends(get_db),
):
    stmt = select(Requisition)

    if status:
        stmt = stmt.where(Requisition.status == status)

    return db.scalars(
        stmt.order_by(Requisition.id.desc())
    ).all()


@router.get("/{req_id}", response_model=RequisitionOut)
def get_requisition(
    req_id: int,
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    item = db.get(Requisition, req_id)

    if not item or (
        item.requester_id != user.id and not _is_admin(user)
    ):
        raise HTTPException(
            status_code=404,
            detail="Requisition not found.",
        )

    return item


@router.patch("/{req_id}/review", response_model=RequisitionOut)
def review_requisition(
    req_id: int,
    body: ReviewIn,
    background_tasks: BackgroundTasks,
    admin=Depends(require_admin),
    db: Session = Depends(get_db),
):
    item = db.get(Requisition, req_id)

    if not item:
        raise HTTPException(
            status_code=404,
            detail="Requisition not found.",
        )

    if item.status != "pending":
        raise HTTPException(
            status_code=409,
            detail=f"Already {item.status}.",
        )

    item.status = body.status
    item.reviewed_by = (
        getattr(admin, "full_name", None) or "Admin"
    )
    item.reviewed_on = date.today()

    db.commit()
    db.refresh(item)

    # Find the employee who submitted the requisition.
    requester = db.query(User).filter(
        User.id == item.requester_id
    ).first()

    # Fall back to the email captured on the requisition form
    # if the associated user record is unavailable.
    if requester and requester.email:
        recipient = requester
    elif item.email:
        recipient = SimpleNamespace(
            email=item.email,
            full_name=item.name,
            organisation=getattr(admin, "organisation", "red_ant"),
        )
    else:
        recipient = None

    if recipient:
        if body.status == "approved":
            email_title = "Your requisition has been approved"
            email_message = (
                f"Hello {item.name}, your requisition "
                f"({item.number}) has been approved. "
                f"Amount: KSh {item.amount}. "
                "Please log in to the system for more details."
            )
        else:
            email_title = "Your requisition has been rejected"
            email_message = (
                f"Hello {item.name}, your requisition "
                f"({item.number}) has been rejected. "
                "Please log in to the system for more details."
            )

        queue_notification_emails(
            background_tasks=background_tasks,
            recipients=[recipient],
            title=email_title,
            message=email_message,
        )

    return item
