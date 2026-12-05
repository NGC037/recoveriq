from fastapi import HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from app.models.tenant import User
from app.models.case import RecoveryCase
from app.models.loan import LoanAccount, Borrower

async def authorize_case_access(
    db: AsyncSession,
    case_id: str,
    current_user: User,
    require_write: bool = False,
    lock_row: bool = False,
) -> tuple[RecoveryCase, LoanAccount, Borrower]:
    if require_write and current_user.role == "EXECUTIVE":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="EXECUTIVE role has read-only access and cannot mutate case state.",
        )

    stmt = (
        select(RecoveryCase, LoanAccount, Borrower)
        .join(LoanAccount, RecoveryCase.loan_id == LoanAccount.id)
        .join(Borrower, LoanAccount.borrower_id == Borrower.id)
        .where(RecoveryCase.id == case_id, RecoveryCase.tenant_id == current_user.tenant_id)
    )
    if lock_row:
        stmt = stmt.with_for_update()

    row = (await db.execute(stmt)).first()
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Case not found in tenant")

    case, loan, borrower = row

    if current_user.role == "AGENT" and case.assigned_agent_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied: Case is not assigned to this agent.",
        )

    if current_user.role == "L2_MANAGER" and current_user.branch_code:
        if borrower.branch_code and borrower.branch_code != current_user.branch_code:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Access denied: Case belongs to another branch.",
            )

    return case, loan, borrower

async def authorize_borrower_access(
    db: AsyncSession,
    borrower_id: str,
    current_user: User,
    require_write: bool = False,
) -> Borrower:
    if require_write and current_user.role == "EXECUTIVE":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="EXECUTIVE role has read-only access and cannot modify borrower records.",
        )

    borrower = (
        await db.execute(
            select(Borrower).where(Borrower.id == borrower_id, Borrower.tenant_id == current_user.tenant_id)
        )
    ).scalar_one_or_none()
    if not borrower:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Borrower not found in tenant")

    if current_user.role == "AGENT":
        assigned_case = (
            await db.execute(
                select(RecoveryCase.id)
                .join(LoanAccount, RecoveryCase.loan_id == LoanAccount.id)
                .where(
                    RecoveryCase.tenant_id == current_user.tenant_id,
                    LoanAccount.borrower_id == borrower.id,
                    RecoveryCase.assigned_agent_id == current_user.id,
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if not assigned_case:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Access denied: Borrower has no case assigned to this agent.",
            )

    if current_user.role == "L2_MANAGER" and current_user.branch_code:
        if borrower.branch_code and borrower.branch_code != current_user.branch_code:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Access denied: Borrower belongs to another branch.",
            )

    return borrower