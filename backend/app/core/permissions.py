from fastapi import HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from app.models.tenant import User
from app.models.loan import LoanAccount, Borrower
from app.models.case import RecoveryCase

async def authorize_case_access(
    db: AsyncSession,
    case_id: str,
    current_user: User,
    require_write: bool = False,
    lock_row: bool = False
) -> tuple[RecoveryCase, LoanAccount, Borrower]:
    """
    Centralized object-level authorization enforcing:
    1. Tenant isolation
    2. Agent assignment ownership (agents can only access/mutate their assigned cases)
    3. Branch-level scope for Level-2 managers
    """
    stmt = (
        select(RecoveryCase, LoanAccount, Borrower)
        .join(LoanAccount, RecoveryCase.loan_id == LoanAccount.id)
        .join(Borrower, LoanAccount.borrower_id == Borrower.id)
        .where(
            RecoveryCase.id == case_id,
            RecoveryCase.tenant_id == current_user.tenant_id
        )
    )
    if lock_row:
        stmt = stmt.with_for_update()

    row = (await db.execute(stmt)).first()
    if not row:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Case not found or outside tenant scope."
        )

    case, loan, borrower = row

    if current_user.role == "AGENT":
        if case.assigned_agent_id != current_user.id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Access denied: case is not assigned to your agent account."
            )
    elif current_user.role == "L2_MANAGER":
        # L2 Managers are scoped to their branch unless HQ
        if current_user.branch_code != "HQ" and case.assigned_agent_id:
            agent = (await db.execute(
                select(User).where(User.id == case.assigned_agent_id)
            )).scalar_one_or_none()
            if agent and agent.branch_code != current_user.branch_code:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Access denied: case belongs to another branch."
                )
    elif current_user.role == "EXECUTIVE":
        if require_write:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Executive role has read-only portfolio visibility."
            )

    return case, loan, borrower