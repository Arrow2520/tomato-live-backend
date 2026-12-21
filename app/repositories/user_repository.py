"""PostgreSQL data access helpers for users and actor profiles."""

from collections.abc import Sequence
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.user import CustomerProfile, RestaurantProfile, RiderProfile, User, UserRole


async def get_user_by_id(session: AsyncSession, user_id: UUID) -> User | None:
    """Fetch a user by UUID primary key."""
    result = await session.execute(select(User).where(User.id == user_id))
    return result.scalar_one_or_none()


async def get_user_by_email(session: AsyncSession, email: str) -> User | None:
    """Fetch a user by normalized lowercase email."""
    result = await session.execute(select(User).where(User.email == email))
    return result.scalar_one_or_none()


async def create_customer_with_profile(
    session: AsyncSession,
    *,
    email: str,
    password_hash: str,
) -> User:
    """Stage a new CUSTOMER user and matching profile within the current transaction."""
    user = User(
        email=email,
        password_hash=password_hash,
        role=UserRole.CUSTOMER,
        is_active=True,
    )
    user.customer_profile = CustomerProfile()
    session.add(user)
    await session.flush()
    return user


async def bulk_add_eval_actors(
    session: AsyncSession,
    *,
    users: Sequence[User],
    restaurants: Sequence[RestaurantProfile],
    riders: Sequence[RiderProfile],
    customers: Sequence[CustomerProfile],
) -> None:
    """Insert evaluation actors and profiles efficiently within a single transaction."""
    if users:
        session.add_all(users)
        await session.flush()
    profiles: list[RestaurantProfile | RiderProfile | CustomerProfile] = [
        *restaurants,
        *riders,
        *customers,
    ]
    if profiles:
        session.add_all(profiles)
        await session.flush()
