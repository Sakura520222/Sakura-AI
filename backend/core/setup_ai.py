"""First-run AI onboarding through the provider catalog and protocol adapters."""

from pydantic import BaseModel, ConfigDict, Field, SecretStr

from backend.core.ai_protocol.account_probe import probe_account
from backend.core.ai_protocol.account_store import ProviderAccount


class SetupAIAccount(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    provider_id: str = Field(min_length=1, max_length=60)
    protocol: str = Field(min_length=1, max_length=40)
    api_base: str = Field(default="", max_length=2048, repr=False)
    api_key: SecretStr = Field(default=SecretStr(""), max_length=8192)
    model: str = Field(default="", max_length=256)

    async def probe(self, *, verify_model: bool) -> dict:
        return await probe_account(
            provider_id=self.provider_id,
            protocol=self.protocol,
            api_base=self.api_base,
            api_key=self.api_key.get_secret_value(),
            model=self.model,
            verify_model=verify_model,
        )

    def to_provider_account(self) -> ProviderAccount:
        return ProviderAccount(
            id="",
            name=self.provider_id,
            provider_id=self.provider_id,
            protocol=self.protocol,
            api_base=self.api_base,
            api_key=self.api_key.get_secret_value().strip(),
            models=[self.model],
            default_model=self.model,
        )


async def verify_restored_ai() -> dict:
    """Use the same resolved route as the runtime when Setup restores a backup."""
    from backend.core.ai_protocol.role_config import ROLE_MAIN, resolve_role_from_config

    route = await resolve_role_from_config(ROLE_MAIN)
    if not route or not route.candidates:
        return {
            "success": False,
            "code": "missing_ai_account",
            "message": "配置并验证至少一个可用的 AI 模型后再完成初始化",
        }
    for model in route.candidates:
        result = await probe_account(
            provider_id=model.provider.id,
            protocol=model.protocol_family.value,
            api_base=model.endpoint.base_url,
            api_key=model.credential,
            model=model.model.model_id,
            verify_model=True,
        )
        if result["success"]:
            return result
    return result
