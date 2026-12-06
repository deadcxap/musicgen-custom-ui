"""Administration of private studio accounts."""

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from app.clients.twitch import TwitchError
from app.storage import ADMIN_ID


class PasswordChange(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    password: str = Field(min_length=8, max_length=1024, repr=False)


class UserCreate(PasswordChange):
    username: str = Field(min_length=1, max_length=80)


def attach_account_routes(app: FastAPI, cookie: str) -> None:
    @app.get("/api/admin/users")
    def list_users(request: Request):
        return {"users": app.state.store.users(request.cookies.get(cookie))}

    @app.post("/api/admin/users", status_code=201)
    def create_user(request: Request, body: UserCreate):
        return app.state.store.create_user(request.cookies.get(cookie), body.username, body.password)

    @app.patch("/api/admin/users/{user_id}")
    def change_password(request: Request, user_id: str, body: PasswordChange):
        try:
            app.state.store.change_user_password(request.cookies.get(cookie), user_id, body.password)
        except KeyError:
            raise HTTPException(404, "Пользователь не найден.") from None
        return {"ok": True}

    @app.delete("/api/admin/users/{user_id}")
    async def delete_user(request: Request, user_id: str):
        token = request.cookies.get(cookie)
        if user_id != ADMIN_ID:
            with app.state.store.connect() as db:
                app.state.store.require_admin_session(db, token)
            try:
                await app.state.twitch.disconnect(user_id)
            except TwitchError as exc:
                raise HTTPException(409, f"Сначала отключите Twitch. {exc}") from None
        try:
            app.state.store.delete_user(token, user_id)
        except KeyError:
            raise HTTPException(404, "Пользователь не найден.") from None
        return {"ok": True}
