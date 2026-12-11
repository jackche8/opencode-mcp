"""Authoritative boundary adapter between pure-stdlib `oc_sdk` and Pydantic `oc_hub` models."""

from __future__ import annotations

from oc_hub.logic.models import (
    HubError,
    McpCatalogItem,
    McpCatalogRef,
    McpCatalogResponse,
    McpCatalogSource,
    McpServerStored,
    McpTransport,
    ModelOption,
    TokenUsage,
)
from oc_sdk.errors import OcSdkError
from oc_sdk.types import (
    McpCatalogEntry as SdkMcpCatalogEntry,
)
from oc_sdk.types import (
    McpCatalogRef as SdkMcpCatalogRef,
)
from oc_sdk.types import (
    McpCatalogResult as SdkMcpCatalogResult,
)
from oc_sdk.types import (
    McpCatalogSource as SdkMcpCatalogSource,
)
from oc_sdk.types import (
    McpServerConfig as SdkMcpServerConfig,
)
from oc_sdk.types import (
    McpTransport as SdkMcpTransport,
)
from oc_sdk.types import (
    ModelOption as SdkModelOption,
)
from oc_sdk.types import (
    TokenUsageSnapshot as SdkTokenUsageSnapshot,
)

# Authoritative HTTP status mapping for every structured OcSdkError code.
# Any unmapped SDK error code fails loudly as HTTP 500 via sdk_error_to_hub_error().
SDK_ERROR_STATUS_MAP: dict[str, int] = {
    "SYSTEM_PROMPT_TOO_LARGE": 400,
    "INVALID_CWD": 400,
    "INVALID_AGENT_ID": 400,
    "UNKNOWN_MCP_SERVER": 400,
    "MCP_CATALOG_MISSING": 400,
    "INVALID_MCP_CONFIG": 400,
    "RECURSIVE_MCP_FORBIDDEN": 400,
    "EMPTY_PROMPT": 400,
    "INVALID_MODEL": 400,
    "INVALID_SESSION_ID": 400,
    "AGENT_BUSY": 409,
    "USAGE_QUERY_TIMEOUT": 504,
    "USAGE_QUERY_FAILED": 502,
    "USAGE_PARSE_FAILED": 502,
    "OC_UPDATE_TIMEOUT": 504,
    "OC_UPDATE_FAILED": 502,
    "ACP_START_FAILED": 502,
    "ACP_PROCESS_EXITED": 502,
    "ACP_TIMEOUT": 502,
    "ACP_RPC_ERROR": 502,
}


def sdk_error_to_hub_error(exc: OcSdkError) -> HubError:
    """Convert any structured `OcSdkError` into a `HubError` using `SDK_ERROR_STATUS_MAP`."""
    status_code = SDK_ERROR_STATUS_MAP.get(exc.code, 500)
    return HubError(
        exc.code,
        exc.message,
        status_code=status_code,
        details=dict(exc.details),
    )


def sdk_model_to_hub(option: SdkModelOption) -> ModelOption:
    return ModelOption(id=option.id, label=option.label, is_default=option.is_default)


def sdk_catalog_entry_to_hub(entry: SdkMcpCatalogEntry) -> McpCatalogItem:
    return McpCatalogItem(
        name=entry.name,
        source=McpCatalogSource(entry.source.value),
        source_path=entry.source_path,
        transport=McpTransport(entry.transport.value),
        command=entry.command,
        args=list(entry.args),
        cwd=entry.cwd,
        url=entry.url,
        enabled=entry.enabled,
        env_keys=list(entry.env_keys),
        header_keys=list(entry.header_keys),
        blocked_reason=entry.blocked_reason,
    )


def sdk_catalog_result_to_hub(result: SdkMcpCatalogResult) -> McpCatalogResponse:
    return McpCatalogResponse(
        cwd=result.cwd,
        items=[sdk_catalog_entry_to_hub(item) for item in result.items],
        warnings=list(result.warnings),
    )


def hub_catalog_ref_to_sdk(ref: McpCatalogRef) -> SdkMcpCatalogRef:
    return SdkMcpCatalogRef(
        name=ref.name,
        source=SdkMcpCatalogSource(ref.source.value),
        enabled=ref.enabled,
    )


def sdk_catalog_ref_to_hub(ref: SdkMcpCatalogRef) -> McpCatalogRef:
    return McpCatalogRef(
        name=ref.name,
        source=McpCatalogSource(ref.source.value),
        enabled=ref.enabled,
    )


def hub_mcp_server_to_sdk(server: McpServerStored) -> SdkMcpServerConfig:
    return SdkMcpServerConfig(
        name=server.name,
        transport=SdkMcpTransport(server.transport.value),
        command=server.command,
        args=tuple(server.args),
        env=dict(server.env),
        cwd=server.cwd,
        url=server.url,
        headers=dict(server.headers),
        enabled=server.enabled,
    )


def hub_token_usage_to_sdk(usage: TokenUsage) -> SdkTokenUsageSnapshot:
    return SdkTokenUsageSnapshot(
        input=usage.input,
        output=usage.output,
        thinking=usage.thinking,
        limit=usage.limit,
    )


def sdk_token_usage_to_hub(snapshot: SdkTokenUsageSnapshot) -> TokenUsage:
    return TokenUsage(
        input=snapshot.input,
        output=snapshot.output,
        thinking=snapshot.thinking,
        limit=snapshot.limit,
    )
