
import uuid

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    Form,
    HTTPException,
    UploadFile,
)
from sqlalchemy.orm import Session

from app.database import get_db
from app.models.onboarding import OnboardingDocument
from app.models.user import User
from app.schemas.onboarding import OnboardingDocumentResponse
from app.auth.dependencies import get_current_user
from app.storage import upload_file, get_signed_url, ONBOARDING_BUCKET
from app.mailer import queue_notification_emails


router = APIRouter(
    prefix="/onboarding-documents",
    tags=["Onboarding Documents"],
)


def get_role(user: User) -> str:
    return str(
        getattr(user.role, "value", user.role)
    ).strip().lower()


def is_hr(user: User) -> bool:
    department = getattr(user, "department", None)

    return bool(
        department
        and department.name
        and department.name.strip().lower() == "hr"
    )


def require_onboarding_reviewer(
    current_user: User = Depends(get_current_user),
) -> User:
    role = get_role(current_user)

    if role in {"admin", "superadmin"} or is_hr(current_user):
        return current_user

    raise HTTPException(
        status_code=403,
        detail="You do not have permission to review onboarding documents.",
    )


def get_onboarding_reviewers(
    db: Session,
    exclude_user_id=None,
) -> list[User]:
    users = db.query(User).all()

    reviewers = []

    for user in users:
        if exclude_user_id and user.id == exclude_user_id:
            continue

        if not getattr(user, "is_active", True):
            continue

        role = get_role(user)

        if role in {"admin", "superadmin"} or is_hr(user):
            reviewers.append(user)

    return reviewers


@router.post("/", response_model=OnboardingDocumentResponse)
def upload_onboarding_document(
    background_tasks: BackgroundTasks,
    document_type: str = Form(...),
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    content = file.file.read()

    key = upload_file(
        ONBOARDING_BUCKET,
        str(current_user.id),
        file.filename,
        content,
        file.content_type,
    )

    # Always create a new submission.
    # Previous submissions remain available as review history.
    new_doc = OnboardingDocument(
        user_id=current_user.id,
        file_key=key,
        document_type=document_type,
        reviewed=False,
    )

    db.add(new_doc)
    db.commit()
    db.refresh(new_doc)

    # Notify HR, admins and superadmins by email.
    reviewers = get_onboarding_reviewers(
        db,
        exclude_user_id=current_user.id,
    )

    queue_notification_emails(
        background_tasks=background_tasks,
        recipients=reviewers,
        title="New onboarding document submitted",
        message=(
            f"{current_user.full_name} has submitted a new "
            f"{document_type} document for review. "
            "Please log in to the system to review the submission."
        ),
    )

    return new_doc


@router.get(
    "/mine",
    response_model=list[OnboardingDocumentResponse],
)
def my_onboarding_documents(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return (
        db.query(OnboardingDocument)
        .filter(OnboardingDocument.user_id == current_user.id)
        .order_by(OnboardingDocument.uploaded_at.desc())
        .all()
    )


@router.get(
    "/",
    response_model=list[OnboardingDocumentResponse],
)
def list_onboarding_documents(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_onboarding_reviewer),
):
    return (
        db.query(OnboardingDocument)
        .order_by(OnboardingDocument.uploaded_at.desc())
        .all()
    )


@router.get("/{doc_id}/url")
def get_onboarding_document_url(
    doc_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    doc = (
        db.query(OnboardingDocument)
        .filter(OnboardingDocument.id == doc_id)
        .first()
    )

    if not doc:
        raise HTTPException(
            status_code=404,
            detail="Document not found",
        )

    role = get_role(current_user)

    # Users can always access their own onboarding documents.
    # Admins, superadmins and HR can access other users' documents.
    if (
        doc.user_id != current_user.id
        and role not in {"admin", "superadmin", "hr"}
        and not is_hr(current_user)
    ):
        raise HTTPException(
            status_code=403,
            detail="You can't view this document",
        )

    return {
        "url": get_signed_url(
            ONBOARDING_BUCKET,
            doc.file_key,
        )
    }


@router.patch(
    "/{doc_id}/review",
    response_model=OnboardingDocumentResponse,
)
def mark_reviewed(
    doc_id: uuid.UUID,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_onboarding_reviewer),
):
    doc = (
        db.query(OnboardingDocument)
        .filter(OnboardingDocument.id == doc_id)
        .first()
    )

    if not doc:
        raise HTTPException(
            status_code=404,
            detail="Onboarding document not found",
        )

    # Only notify the employee the first time it is marked reviewed.
    was_already_reviewed = doc.reviewed

    doc.reviewed = True

    db.commit()
    db.refresh(doc)

    if not was_already_reviewed:
        employee = (
            db.query(User)
            .filter(User.id == doc.user_id)
            .first()
        )

        if employee and employee.email:
            queue_notification_emails(
                background_tasks=background_tasks,
                recipients=[employee],
                title="Your onboarding document has been reviewed",
                message=(
                    f"Hello {employee.full_name}, your "
                    f"{doc.document_type} document has been reviewed. "
                    "Please log in to the system to check your onboarding documents."
                ),
            )

    return doc
