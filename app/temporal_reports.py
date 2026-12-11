"""Temporal client boundary, imported only for explicitly enabled reports."""

import asyncio
from datetime import timedelta

from temporalio.client import Client, WorkflowUpdateFailedError
from temporalio.common import WorkflowIDConflictPolicy, WorkflowIDReusePolicy
from temporalio.exceptions import WorkflowAlreadyStartedError
from temporalio.service import RPCError, RPCStatusCode

from app.audit import AuditUnavailable
from app.settings import Settings
from app.temporal_workflow import WORKFLOW_NAME
from app.workflow_common import WorkflowConflict

_RPC_TIMEOUT = timedelta(seconds=5)


async def connect(settings: Settings) -> Client:
    try:
        async with asyncio.timeout(6):
            client = await Client.connect(
                settings.temporal_address, namespace=settings.temporal_namespace, connect_timeout=_RPC_TIMEOUT
            )
            if not await client.service_client.check_health(timeout=_RPC_TIMEOUT):
                raise AuditUnavailable("Temporal service is unhealthy")
    except (TimeoutError, RuntimeError, RPCError) as exc:
        raise AuditUnavailable("Configured Temporal service is unavailable") from exc
    return client


async def start(client, settings, state):
    try:
        handle = await client.start_workflow(
            WORKFLOW_NAME,
            {
                "run_id": state["run_id"],
                "read_context": state["read_context"],
                "text_release_id": state.get("text_release_id"),
            },
            id=state["workflow_id"],
            task_queue=settings.temporal_task_queue,
            id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
            id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE,
            rpc_timeout=_RPC_TIMEOUT,
        )
    except WorkflowAlreadyStartedError as exc:
        return exc.run_id
    except RPCError as exc:
        raise AuditUnavailable("Temporal could not start the report. Retry with the same operation key.") from exc
    return handle.first_execution_run_id


async def submit(settings, state, command):
    client = await connect(settings)
    handle = client.get_workflow_handle(state["workflow_id"], run_id=state.get("temporal_run_id"))
    try:
        await handle.execute_update("submit_command", command, rpc_timeout=_RPC_TIMEOUT)
    except WorkflowUpdateFailedError as exc:
        raise WorkflowConflict("Report checkpoint changed; reload the run") from exc
    except RPCError as exc:
        if exc.status in {RPCStatusCode.NOT_FOUND, RPCStatusCode.FAILED_PRECONDITION}:
            raise WorkflowConflict("Report workflow has closed or the checkpoint changed") from exc
        raise AuditUnavailable("Temporal could not confirm the report command") from exc
