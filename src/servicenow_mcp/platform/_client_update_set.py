"""CI/CD API operations that move one retrieved update set."""

from typing import Any

from servicenow_mcp.platform._client_transport import ServiceNowRequestClient


class UpdateSetApiClient(ServiceNowRequestClient):
    """Start one update set job, or read the progress of a job."""

    def _cicd_url(self, *segments: str) -> str:
        """Build a CI/CD API URL."""
        return (
            f"{self._settings.servicenow_instance_url}/api/sn_cicd/{'/'.join(segments)}"
        )

    async def retrieve_update_set(self, update_set_id: str, source_id: str) -> Any:
        """Start retrieval of one source update set without a requested preview."""
        # cleanup_retrieved stays at its default: true deletes the earlier import.
        return await self._start_update_set_job(
            "retrieve",
            params={
                "update_set_id": update_set_id,
                "update_source_id": source_id,
                "auto_preview": "false",
            },
        )

    async def preview_update_set(self, remote_update_set_id: str) -> Any:
        """Start the platform preview of one retrieved update set."""
        return await self._start_update_set_job("preview", remote_update_set_id)

    async def commit_update_set(self, remote_update_set_id: str) -> Any:
        """Start the commit of one previewed update set."""
        # force_commit is a String parameter. Omit it so that "false" cannot be read as truthy.
        return await self._start_update_set_job("commit", remote_update_set_id)

    async def get_cicd_progress(self, progress_id: str) -> Any:
        """Read the progress of one CI/CD job."""
        response = await self._ensure_client().get(
            self._cicd_url("progress", progress_id), headers=await self._headers()
        )
        self._raise_for_status(response)
        return self._extract_json_result(response)

    async def _start_update_set_job(
        self, *segments: str, params: dict[str, str] | None = None
    ) -> Any:
        response = await self._ensure_client().post(
            self._cicd_url("update_set", *segments),
            headers=await self._headers(),
            params=params,
        )
        self._raise_for_status(response)
        return self._extract_json_result(response)
