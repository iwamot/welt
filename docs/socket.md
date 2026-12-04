# Running Welt as a Resident Process

As a resident process, Welt connects to Slack over Socket Mode: `main.py` holds the connection open, and Slack pushes events down it. Nothing has to be reachable from the internet, so there is no request URL to configure. The container image [`ghcr.io/iwamot/welt`](https://github.com/iwamot/welt/pkgs/container/welt) packages that process for hosting.

The setup below assumes you already have an agent that speaks [AG-UI](ag-ui.md), on AgentCore Runtime or served over HTTP elsewhere, such as behind an AgentCore Gateway or on Lambda Web Functions, for Welt to invoke.

## Setup

1. Create a Slack app from [`manifest.yml`](../manifest.yml) — [the pre-filled creation screen][create-app] is the quickest way there. Choose your workspace, then **Next**, **Create and Install**, and **Allow**. Two tokens come out of it, both on the screen that says the app is ready, under **Your app credentials**:

   - The **Bot token** (`xoxb-...`).
   - The **App token** (`xapp-1-...`).

   If you closed that screen, the bot token is under **Install App** and the app token under **Basic Information > App-Level Tokens**.

2. Run the image with those tokens and the ARN to invoke:

   ```sh
   docker run -it \
     -e SLACK_APP_TOKEN=xapp-1-... \
     -e SLACK_BOT_TOKEN=xoxb-... \
     -e AGENT_ARN=arn:aws:bedrock-agentcore:... \
     ghcr.io/iwamot/welt:latest
   ```

   Welt picks up AWS credentials the standard SDK way. The container cannot see your local profile, so pass them in as environment variables too, or let the hosting environment's IAM role provide them on AWS. Either identity needs `bedrock-agentcore:InvokeAgentRuntime`, and `bedrock-agentcore:InvokeAgentRuntimeForUser` because Welt sends the verified Slack user as the [`runtimeUserId`](ag-ui.md#session-and-identity).

## Notes

- To invoke an agent by URL instead, such as through an [AgentCore Gateway](gateway.md), replace `AGENT_ARN` in the container command with `AGENT_URL`, `AGENT_SIGV4_SERVICE` and `AGENT_SIGV4_REGION`; [Invoking an Agent by URL](agent-url.md) covers the permissions.
- To take [requests from outside Slack](queue.md) from an SQS queue, add `-e SQS_QUEUE_URL=<queue-url>` to the container command, and grant the container's AWS identity `sqs:ReceiveMessage`, `sqs:DeleteMessage`, and `sqs:ChangeMessageVisibility` on the queue.
- [Configuration](../README.md#configuration) lists the optional environment variables.
- Running from source works the same way: `uv run --env-file .env main.py`, as in the Quick Start, with `AGENT_ARN` added to the `.env` file.
- Running more than one replica is fine, during a rolling update or all the time. Slack's [Socket Mode guide](https://docs.slack.dev/apis/events-api/using-socket-mode/#connections) allows up to 10 open connections per app and says that "each payload may be sent to any of the connections", so no replica can count on receiving a given event. Welt keeps nothing per thread in the process: interrupt state lives in the Slack message, history is read back from the thread, and the session lives on AgentCore. Slack does not promise that a payload never reaches two connections, so if a repeated turn would matter, make the agent's side effects idempotent.

[create-app]: https://api.slack.com/apps?new_app=1&manifest_yaml=display_information%3A%0A%20%20name%3A%20Welt%0Afeatures%3A%0A%20%20app_home%3A%0A%20%20%20%20home_tab_enabled%3A%20false%0A%20%20%20%20messages_tab_enabled%3A%20true%0A%20%20%20%20messages_tab_read_only_enabled%3A%20false%0A%20%20bot_user%3A%0A%20%20%20%20display_name%3A%20Welt%0A%20%20%20%20always_online%3A%20true%0Aoauth_config%3A%0A%20%20scopes%3A%0A%20%20%20%20bot%3A%0A%20%20%20%20%20%20-%20channels%3Ahistory%0A%20%20%20%20%20%20-%20chat%3Awrite%0A%20%20%20%20%20%20-%20files%3Aread%0A%20%20%20%20%20%20-%20files%3Awrite%0A%20%20%20%20%20%20-%20groups%3Ahistory%0A%20%20%20%20%20%20-%20im%3Ahistory%0A%20%20%20%20%20%20-%20mpim%3Ahistory%0A%20%20%20%20%20%20-%20reactions%3Awrite%0A%20%20%20%20%20%20-%20users%3Aread%0Asettings%3A%0A%20%20event_subscriptions%3A%0A%20%20%20%20bot_events%3A%0A%20%20%20%20%20%20-%20message.channels%0A%20%20%20%20%20%20-%20message.groups%0A%20%20%20%20%20%20-%20message.im%0A%20%20%20%20%20%20-%20message.mpim%0A%20%20interactivity%3A%0A%20%20%20%20is_enabled%3A%20true%0A%20%20socket_mode_enabled%3A%20true%0A
