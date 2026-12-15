"""Example: a pydantic-ai agent that controls its own Docker network.

    pip install pydantic-ai-slim           # (optional extra; verified 2.81.0)
    python examples/pydantic_ai_agent.py   # inside the agent container

Gated operations end the run with DeferredToolRequests; a human approves on
the host (dockerctl-confirm approve <intent_id>) and the run is resumed.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from pydantic_ai import Agent, DeferredToolRequests, DeferredToolResults  # noqa: E402

from client.dockerctl_client import DockerCtlClient  # noqa: E402
from client.pydantic_ai_dockerctl import DockerCtl  # noqa: E402

client = DockerCtlClient(os.environ.get("DOCKERCTL_BASE_URL", "https://GATEWAY-HOST:8443"),
                         secrets_dir=os.environ.get("DOCKERCTL_SECRETS_DIR", "/run/secrets/dockerctl"))
agent = Agent(os.environ.get("MODEL", "anthropic:claude-sonnet-5-5"),
              output_type=[str, DeferredToolRequests],
              capabilities=[DockerCtl(client)])

result = agent.run_sync(sys.argv[1] if len(sys.argv) > 1 else "List the containers you can operate.")
while isinstance(result.output, DeferredToolRequests):
    requests = result.output
    for call in requests.approvals:
        meta = requests.metadata.get(call.tool_call_id, {})
        print("HOST APPROVAL NEEDED:", meta.get("approve_command"), "for", call.tool_name, call.args)
    input("Press Enter once the host operator has approved... ")
    result = agent.run_sync(
        message_history=result.all_messages(),
        deferred_tool_results=DeferredToolResults(
            approvals={c.tool_call_id: True for c in requests.approvals},
            metadata=requests.metadata))
print(result.output)
