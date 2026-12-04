# Welt

[![ghcr.io](https://img.shields.io/github/v/release/iwamot/welt?logo=docker&label=ghcr.io)](https://github.com/iwamot/welt/pkgs/container/welt)

**A Slack frontend for AG-UI agents on Amazon Bedrock AgentCore and AWS Lambda Web Functions.**

![Welt in a Slack thread: a request is sent, the agent streams a reply, pauses on an approval question with Approve/Cancel buttons and a text field, and proceeds once approved](docs/images/interrupt-demo.gif)

Welt forwards conversations to your agent on AgentCore Runtime or Lambda Web Functions, and streams the reply back into the Slack thread.

You focus on the agent — model, tools, MCP, memory. Welt handles the Slack side — tokens, event intake, history fetch, streaming rendering, and uploading the files your agent generates.

The pieces line up like this:

```
Slack ⇄ Welt ⇄ AgentCore Runtime or Lambda Web Functions
                └── your agent, served by its framework's AG-UI integration
```

Welt speaks [AG-UI](https://docs.ag-ui.com), so an agent built on Strands Agents, LangGraph, the OpenAI Agents SDK, Mastra, or another framework with an AG-UI integration needs nothing made for Welt — see [The Agent Side](docs/ag-ui.md).

## Quick Start

The Quick Start runs everything on your machine — Welt in one terminal, a sample agent in another. Nothing is deployed. You need a Slack workspace where you can install apps, and [uv](https://docs.astral.sh/uv/). Deployment comes after, once the conversation works — see [Deployment](#deployment).

### 1. Create a Slack App

- Go to <https://api.slack.com/apps> and create a new Slack app from [`manifest.yml`](manifest.yml) — or open [the pre-filled creation screen][create-app] to skip the copy and paste. Choose your workspace, then **Next**, **Create and Install**, and **Allow**.
- On the screen that says the app is ready, open **Your app credentials** and copy the **Bot token** (`xoxb-...`) and the **App token** (`xapp-1-...`). If you closed that screen, the bot token is under **Install App** and the app token under **Basic Information > App-Level Tokens**.

### 2. Get the Code and Create a `.env` File

Clone this repository:

```sh
git clone https://github.com/iwamot/welt.git
cd welt
```

Then save your Slack tokens in a `.env` file at the repository root ([`.env.sample`](.env.sample) lists all supported variables):

```sh
SLACK_APP_TOKEN=xapp-1-...
SLACK_BOT_TOKEN=xoxb-...
```

With neither `AGENT_ARN` nor `AGENT_URL` set, Welt runs in local mode: it forwards conversations to the agent at `http://localhost:8080`.

### 3. Run Welt

Run Welt with [uv](https://docs.astral.sh/uv/):

```sh
uv run --env-file .env main.py
```

It connects to Slack and waits. In local mode Welt itself needs no AWS credentials — the agent process is the one calling AWS.

### 4. Run a Sample Agent

In another terminal, start one of the [samples](https://github.com/iwamot/welt-samples) as its README says. It serves on `http://localhost:8080`, where Welt is pointing.

### 5. Say Hello!

Invite the bot to a channel (`/invite @Welt`) and mention it, or send it a DM. Welt streams the agent's reply into the thread; the sample's README suggests things to try.

To continue the conversation, reply in that thread. A post outside it starts a new conversation with no history, in a DM too. In a channel, replies need no mention when the thread's first post mentions the bot; otherwise, mention it in each post.

## Deployment

The Quick Start keeps everything on your machine. For real use, the agent goes to AgentCore or AWS Lambda, and Welt goes somewhere it keeps running.

**The agent** is your own, serving AG-UI, in one of two places:

- On AgentCore Runtime. A [sample](https://github.com/iwamot/welt-samples) makes a fine start, deployed as it is; each sample's README says what to set there. `AGENT_ARN` is the agent runtime ARN.
- Served over HTTP anywhere else — behind an [AgentCore Gateway](docs/gateway.md) or on AWS Lambda Web Functions, for two. `AGENT_URL` is its base URL; see [Invoking an Agent by URL](docs/agent-url.md).

To invoke an agent on AgentCore Runtime, add `AGENT_ARN` to your `.env` file and restart Welt:

```sh
AGENT_ARN=arn:aws:bedrock-agentcore:...
```

Welt now picks up your AWS credentials the standard SDK way, and that identity needs `bedrock-agentcore:InvokeAgentRuntime` and `bedrock-agentcore:InvokeAgentRuntimeForUser` on the agent, since Welt sends the verified Slack user as the [`runtimeUserId`](docs/ag-ui.md#session-and-identity).

**Welt** then goes to one of two places, whichever the agent is:

- [Running Welt as a Resident Process](docs/socket.md) — Socket Mode, so no public URL is involved. Runs as a container on ECS or any host you already have.
- [Running Welt on AWS Lambda](docs/lambda.md) — no always-on process, no cost while idle. Slack reaches it at a Function URL.

How long one reply can run is the shorter of two limits, one on each side:

- **Welt**: on Lambda, the function's 15-minute [timeout](https://docs.aws.amazon.com/lambda/latest/dg/configuration-timeout.html), the most Lambda allows; as a resident process, none of its own.
- **The agent**: on AgentCore Runtime, the 60-minute [streaming maximum duration](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/bedrock-agentcore-limits.html), which cannot be raised; an agent served by URL, whatever its host allows — a Lambda Web Function request at most 900 seconds.

Separately, an agent that sends nothing for 60 seconds is treated as a stalled connection, wherever it runs.

Welt has no user allowlist: anyone who can DM the bot, or post in a channel it is in, reaches the agent, and so does anything that can send to its [SQS queue](docs/queue.md), if one is set. The agent receives the verified Slack user as [`runtimeUserId`](docs/ag-ui.md#session-and-identity), so per-user rules go there; a request from the queue carries none, since nobody Slack verified asked.

### Lambda release ZIP

For releases that include a Lambda ZIP, download `welt-lambda-*.zip` and `template.yaml` from **Assets** in [GitHub Releases](https://github.com/iwamot/welt/releases). The ZIP filename includes the Python runtime version and Linux architecture. To download both assets for a specific Welt version, replace `vX.Y.Z` with that release's tag:

```sh
gh release download vX.Y.Z --repo iwamot/welt --pattern 'welt-lambda-*.zip' --pattern template.yaml
```

To deploy with a tool other than AWS SAM, read `welt-lambda.json` from the same release, so a deployment pinned to a Welt version follows its runtime without hard-coding it. The file is a JSON object with these string fields:

- `zip`: the filename of the ZIP in the same release
- `runtime`: the Lambda runtime identifier, such as `python3.14`
- `architecture`: the instruction set architecture, `arm64` or `x86_64`
- `handler`: the function handler inside the ZIP

See the [Lambda guide](docs/lambda.md) for deployment steps.

## Features

- [Files](docs/files.md) — file input from Slack uploads, and uploading the files your agent generates back into the thread.
- [Interrupts](docs/interrupts.md) — human-in-the-loop: a tool (or hook) that interrupts pauses the run and becomes buttons or a text field in the thread; the answer resumes it.
- [The Agent Side](docs/ag-ui.md) — what Welt sends the agent over AG-UI, what it renders of the reply, and the integrations it has been tried with.
- [Requests from Outside Slack](docs/queue.md) — a job, an alarm or another agent asks through an Amazon SQS queue, and Welt answers in a channel without anyone mentioning it.

## Configuration

Optional environment variables, all with working defaults:

| Variable | Default | Description |
|----------|---------|-------------|
| `AGENT_ARN` | (unset) | The AgentCore Runtime agent to invoke, as its own ARN or as one of its endpoints' (`.../runtime-endpoint/<name>`); an endpoint ARN selects that endpoint, and an ARN naming none invokes the `DEFAULT` endpoint. With this and `AGENT_URL` both unset, Welt invokes the local agent at `http://localhost:8080` for development. |
| `AGENT_URL` | (unset) | The base URL of an agent served over HTTP outside AgentCore Runtime, such as behind an AgentCore Gateway or on AWS Lambda. Welt POSTs each run to its `/invocations`. Cannot be combined with `AGENT_ARN`. See [Invoking an Agent by URL](docs/agent-url.md). |
| `AGENT_SIGV4_SERVICE` | (unset) | The service name to sign `AGENT_URL` requests for with SigV4, using Welt's AWS credentials: `bedrock-agentcore` for an AgentCore Gateway, `lambda` for a Lambda Web Function. Set it with `AGENT_SIGV4_REGION`; leave both unset to send the requests unsigned. |
| `AGENT_SIGV4_REGION` | (unset) | The region to sign `AGENT_URL` requests for. Set it with `AGENT_SIGV4_SERVICE`. |
| `PAUSED_RUN_BUCKET` | (unset) | The name of an S3 bucket for AG-UI runs that wait for an answer and are too large for a Slack message. On Lambda, deploy with `PausedRunBucket` instead. See [Large Approvals](docs/ag-ui.md#large-approvals). |
| `FILE_BUCKET` | (unset) | The name of an S3 bucket to keep copies of Slack files in, so each file is downloaded once rather than on every reply. On Lambda, deploy with `FileBucket` instead. See [Keeping copies in S3](docs/files.md#keeping-copies-in-s3). |
| `SQS_QUEUE_URL` | (unset) | Socket Mode only: the URL of an Amazon SQS FIFO queue to take requests from outside Slack from. See [Requests from Outside Slack](docs/queue.md). On Lambda, deploy with `QueueArn` instead. |
| `FILE_INPUT_MODALITIES` | (unset) | Comma-separated modalities to accept from Slack uploads; unset disables file input. See [Files](docs/files.md). |
| `LOG_LEVEL` | `INFO` | Logging level for Welt's own loggers, including those of cobito, the package that holds Welt's Slack side. |
| `DEPS_LOG_LEVEL` | `INFO` | Logging level for dependency libraries (botocore, slack_bolt, ...). Separate from `LOG_LEVEL` because botocore logs credential material at `DEBUG`. |
| `SLACK_SECRET_ARN` | (unset) | On Lambda, the ARN of a Secrets Manager secret holding `SLACK_BOT_TOKEN` and `SLACK_SIGNING_SECRET` as JSON keys. Welt reads it instead of those environment variables and reads it again after five minutes, so an edited secret takes effect within five minutes; a credential set in both places comes from the secret, with a warning. See [Lambda](docs/lambda.md). |
| `SLACK_STREAM_BUFFER_SIZE` | `256` | Markdown characters buffered before each streaming update; larger values mean fewer Slack API calls. |

## Contributing

Contributions are welcome! Please see our [Contributing Guide](CONTRIBUTING.md) for details.

## Related Projects

- [iwamot/collmbo](https://github.com/iwamot/collmbo) — A Slack bot for chatting with 100+ LLMs directly, no AI agent to implement or deploy. Pick Collmbo for plain LLM chat, Welt for your own agent.

## License

MIT

[create-app]: https://api.slack.com/apps?new_app=1&manifest_yaml=display_information%3A%0A%20%20name%3A%20Welt%0Afeatures%3A%0A%20%20app_home%3A%0A%20%20%20%20home_tab_enabled%3A%20false%0A%20%20%20%20messages_tab_enabled%3A%20true%0A%20%20%20%20messages_tab_read_only_enabled%3A%20false%0A%20%20bot_user%3A%0A%20%20%20%20display_name%3A%20Welt%0A%20%20%20%20always_online%3A%20true%0Aoauth_config%3A%0A%20%20scopes%3A%0A%20%20%20%20bot%3A%0A%20%20%20%20%20%20-%20channels%3Ahistory%0A%20%20%20%20%20%20-%20chat%3Awrite%0A%20%20%20%20%20%20-%20files%3Aread%0A%20%20%20%20%20%20-%20files%3Awrite%0A%20%20%20%20%20%20-%20groups%3Ahistory%0A%20%20%20%20%20%20-%20im%3Ahistory%0A%20%20%20%20%20%20-%20mpim%3Ahistory%0A%20%20%20%20%20%20-%20reactions%3Awrite%0A%20%20%20%20%20%20-%20users%3Aread%0Asettings%3A%0A%20%20event_subscriptions%3A%0A%20%20%20%20bot_events%3A%0A%20%20%20%20%20%20-%20message.channels%0A%20%20%20%20%20%20-%20message.groups%0A%20%20%20%20%20%20-%20message.im%0A%20%20%20%20%20%20-%20message.mpim%0A%20%20interactivity%3A%0A%20%20%20%20is_enabled%3A%20true%0A%20%20socket_mode_enabled%3A%20true%0A
