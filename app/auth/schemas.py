from pydantic import BaseModel, Field


class OtpRequestIn(BaseModel):
    identifier: str = Field(min_length=3, max_length=160)


class OtpVerifyIn(BaseModel):
    identifier: str = Field(min_length=3, max_length=160)
    code: str = Field(pattern=r"^\d{6}$")


class RefreshIn(BaseModel):
    refresh_token: str = Field(min_length=20, max_length=200)
