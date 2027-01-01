"""JSON 配置边界；只读取指定文件，路径始终相对项目根，不读取环境变量。"""

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal, Self
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    StringConstraints,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic.alias_generators import to_camel

type NonEmptyText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
# 允许字母、数字、下划线、连字符以及单个点号分隔（如 deepseek-v4.1），同时拦截 .. 与路径分隔符。
type ProfileId = Annotated[NonEmptyText, StringConstraints(max_length=128, pattern=r"^[a-zA-Z0-9_-]+(?:\.[a-zA-Z0-9_-]+)*$")]
type PositiveSafeInt = Annotated[int, Field(gt=0, le=9_007_199_254_740_991)]


class FileSettings(BaseModel):
    """配置使用 camelCase；拒绝拼错字段，避免配置看似生效但实际被忽略。"""

    model_config = ConfigDict(alias_generator=to_camel, extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)


class ServerSettings(FileSettings):
    """监听配置；开发阶段通过独立文件使用 3001，避免占用旧服务端口。"""

    host: NonEmptyText
    port: Annotated[int, Field(ge=1, le=65_535)]


class StorageSettings(FileSettings):
    """databasePath 为文件路径；只在启动生命周期中打开和迁移。"""

    database_path: NonEmptyText


class ProviderSettings(FileSettings):
    """Provider 凭据仅供服务端使用；SecretStr 防止 repr 意外暴露密钥。"""

    api_key: SecretStr = Field(repr=False)
    base_url: NonEmptyText
    wire_api: Literal["chat_completions", "responses"] = "chat_completions"
    include_stream_usage: bool
    connect_timeout_seconds: Annotated[int, Field(ge=1, le=120)] = 10
    read_timeout_seconds: Annotated[int, Field(ge=1, le=600)] = 60
    max_attempts: Annotated[int, Field(ge=1, le=3)] = 2

    @field_validator("api_key")
    @classmethod
    def require_api_key(cls, value: SecretStr) -> SecretStr:
        secret = value.get_secret_value()
        stripped = secret.strip()
        if not stripped:
            raise ValueError("apiKey 不能为空")
        validated = SecretStr(stripped)
        return validated

    @field_validator("base_url")
    @classmethod
    def require_http_url(cls, value: str) -> str:
        parsed = urlsplit(value)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("baseUrl 必须是 HTTP(S) 地址")
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("baseUrl 不能包含凭据、查询参数或片段")
        normalized = value.rstrip("/")
        return normalized


class ProfileSettings(FileSettings):
    """模型选择参数；historyLimit 为消息条数，省略保留旧版无限制语义。"""

    id: ProfileId
    name: NonEmptyText
    model: NonEmptyText
    system_prompt: NonEmptyText | None = None
    history_limit: PositiveSafeInt | None = None
    supports_tools: bool = True
    provider_id: ProfileId | None = None
    fallback_profile_id: ProfileId | None = None
    reasoning_effort: Literal["minimal", "low", "medium", "high", "xhigh"] | None = None

    @field_validator("fallback_profile_id", "history_limit", "system_prompt", "provider_id", "reasoning_effort", mode="before")
    @classmethod
    def reject_explicit_null(cls, value: object) -> object:
        # 默认值可以表示未提供；JSON 明确给 null 与旧 TS 一样视为配置错误。
        if value is None:
            raise ValueError("可选字段应省略，不能为 null")
        return value


class AgentSettings(FileSettings):
    """全局模型清单；默认 ID 必须唯一引用一个已配置模型。"""

    default_profile_id: ProfileId
    profiles: Annotated[list[ProfileSettings], Field(min_length=1)]

    @model_validator(mode="after")
    def validate_profile_references(self) -> Self:
        identifiers = [profile.id for profile in self.profiles]
        unique_identifiers = set(identifiers)
        unique_count = len(unique_identifiers)
        identifier_count = len(identifiers)
        if unique_count != identifier_count:
            raise ValueError("profiles 中的 id 不能重复")
        if self.default_profile_id not in identifiers:
            raise ValueError("defaultProfileId 必须引用 profiles 中的配置")
        for profile in self.profiles:
            fallback_id = profile.fallback_profile_id
            if fallback_id is None:
                continue
            if fallback_id == profile.id or fallback_id not in unique_identifiers:
                raise ValueError("fallbackProfileId 必须引用其他已配置模型")
        return self


class RuntimeSettings(FileSettings):
    """每条用户消息的独立运行上限；字符预算按 Python Unicode 码点计算。"""

    max_model_calls: PositiveSafeInt = 12
    max_tool_executions: PositiveSafeInt = 24
    max_activated_skills: PositiveSafeInt = 4
    max_resource_reads: PositiveSafeInt = 8
    max_resource_characters: PositiveSafeInt = 16_000
    max_disclosure_characters: PositiveSafeInt = 64_000
    max_context_characters: PositiveSafeInt = 128_000


class DokkanWebSettings(FileSettings):
    """可选的 dokkan-web 只读数据与计算服务配置；不配置时仅启用内置 Skill 工具。"""

    base_url: NonEmptyText
    connect_timeout_seconds: Annotated[int, Field(ge=1, le=30)] = 5
    read_timeout_seconds: Annotated[int, Field(ge=1, le=120)] = 15
    auth_header_name: NonEmptyText | None = None
    auth_token: SecretStr | None = Field(default=None, repr=False)

    @field_validator("base_url")
    @classmethod
    def require_http_url(cls, value: str) -> str:
        parsed = urlsplit(value)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("dokkanWeb.baseUrl 必须是 HTTP(S) 地址")
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("dokkanWeb.baseUrl 不能包含凭据、查询参数或片段")
        normalized = value.rstrip("/")
        return normalized


class QqSettings(FileSettings):
    enabled: bool = False
    onebot_api_base_url: NonEmptyText
    onebot_access_token: SecretStr | None = Field(default=None, repr=False)
    webhook_secret: SecretStr | None = Field(default=None, repr=False)
    bot_qq: PositiveSafeInt | None = None
    allowed_group_ids: list[PositiveSafeInt] = Field(default_factory=list)
    allow_private: bool = True
    render_image: bool = True
    chrome_path: NonEmptyText | None = None
    profile_id: ProfileId | None = None
    request_timeout_seconds: Annotated[int, Field(ge=5, le=300)] = 120

    @field_validator("onebot_api_base_url")
    @classmethod
    def validate_api_url(cls, value: str) -> str:
        parsed = urlsplit(value)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.port == 0:
            raise ValueError("qq.onebotApiBaseUrl 必须是 HTTP(S) 地址")
        if parsed.username is not None or "?" in value or "#" in value or " " in parsed.netloc:
            raise ValueError("qq.onebotApiBaseUrl 不能包含凭据、查询参数或片段")
        normalized = value.rstrip("/")
        return normalized


class Settings(FileSettings):
    """兼容既有配置层级；runtime 与 dokkanWeb 均可省略。"""

    server: ServerSettings
    storage: StorageSettings
    provider: ProviderSettings | None = None
    providers: dict[ProfileId, ProviderSettings] | None = None
    default_provider_id: ProfileId | None = None
    agents: AgentSettings
    skills_directory: NonEmptyText | None = None
    dokkan_web: DokkanWebSettings | None = None
    qq: QqSettings | None = None
    runtime: RuntimeSettings = Field(default_factory=RuntimeSettings)

    @model_validator(mode="after")
    def validate_providers(self) -> Self:
        if (self.provider is None) == (self.providers is None):
            raise ValueError("provider 与 providers 必须且只能配置其一")
        if self.providers == {}:
            raise ValueError("providers 不能为空")
        providers = self.resolved_providers()
        if self.default_provider_id is not None and self.default_provider_id not in providers:
            raise ValueError("defaultProviderId 必须引用已配置的供应商")
        if self.qq is not None and self.qq.profile_id is not None:
            profile_ids = {profile.id for profile in self.agents.profiles}
            if self.qq.profile_id not in profile_ids:
                raise ValueError("qq.profileId 必须引用已配置的模型")
        for profile in self.agents.profiles:
            if profile.provider_id is not None and profile.provider_id not in providers:
                raise ValueError(f"模型 {profile.id} 的 providerId 必须引用已配置的供应商")
        return self

    def resolved_providers(self) -> dict[str, ProviderSettings]:
        if self.provider is not None:
            return {"default": self.provider}
        assert self.providers is not None
        providers = dict(self.providers)
        return providers

    def resolved_default_provider_id(self) -> str:
        if self.default_provider_id is not None:
            return self.default_provider_id
        providers = self.resolved_providers()
        provider_ids = iter(providers)
        first_id = next(provider_ids)
        return first_id


@dataclass(frozen=True, slots=True)
class LoadedSettings:
    """带明确路径基准的配置快照；路径解析不创建目录或访问真实数据库。"""

    settings: Settings
    backend_root: Path
    configuration_path: Path

    @property
    def static_directory(self) -> Path:
        """前端与 backend 为同级部署目录；不随配置文件所在目录变化。"""
        path = self.backend_root.parent / "web/dist"
        return path

    def resolve_backend_path(self, value: str) -> Path:
        """绝对路径保持语义，相对路径锚定后端根而非启动目录或配置目录。"""
        path = self.backend_root / value
        resolved = path.resolve()
        return resolved

    @property
    def database_path(self) -> Path:
        path = self.resolve_backend_path(self.settings.storage.database_path)
        return path

    @property
    def skills_directory(self) -> Path | None:
        value = self.settings.skills_directory
        if not value:
            return None
        path = self.resolve_backend_path(value)
        return path


class ConfigurationError(ValueError):
    """启动配置无效；消息只含字段位置和错误类别，不含配置原文或密钥。"""


def load_settings(backend_root: Path, configuration_path: Path | None = None) -> LoadedSettings:
    """以后端根读取配置，不回退旧配置；失败抛脱敏异常，无数据库或网络副作用。"""
    root = backend_root.resolve()
    if configuration_path is None:
        configuration_path = Path("config/stargazer-agent.json")
    requested_path = root / configuration_path
    path = requested_path.resolve()
    try:
        content = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        raise ConfigurationError(f"无法读取 UTF-8 配置文件：{path}") from None
    try:
        payload = json.loads(content)
    except (ValueError, RecursionError):
        raise ConfigurationError(f"配置文件不是有效 JSON：{path}") from None
    try:
        settings = Settings.model_validate(payload)
    except ValidationError as error:
        # 不使用 str(error)：跨字段校验错误可能携带整个含密钥的输入对象。
        locations: list[str] = []
        errors = error.errors(include_input=False, include_context=False)
        for item in errors:
            components = map(str, item["loc"])
            location = ".".join(components)
            locations.append(f"{location or '配置根节点'} ({item['type']})")
        description = "; ".join(locations)
        raise ConfigurationError("配置校验失败：" + description) from None
    loaded = LoadedSettings(settings, root, path)
    return loaded
