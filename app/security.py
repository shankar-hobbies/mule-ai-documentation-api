import os
import secrets

from fastapi import Header, HTTPException, status


def verify_credentials(
    x_username: str = Header(..., alias="X-Username"),
    x_password: str = Header(..., alias="X-Password"),
) -> None:
    expected_username = os.environ.get("API_USERNAME", "")
    expected_password = os.environ.get("API_PASSWORD", "")
    if not expected_username or not expected_password:
        # Fail closed: without configured credentials every request is rejected,
        # otherwise empty headers would match the empty defaults.
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="API credentials not configured — set API_USERNAME and API_PASSWORD",
        )
    username_ok = secrets.compare_digest(x_username.encode(), expected_username.encode())
    password_ok = secrets.compare_digest(x_password.encode(), expected_password.encode())
    if not (username_ok and password_ok):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid credentials",
        )
