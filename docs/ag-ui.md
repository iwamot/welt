# The Agent Side

Welt talks to the agent over [AG-UI](https://docs.ag-ui.com). Agent frameworks have AG-UI integrations of their own, so the agent needs nothing made for Welt: it serves its framework's AG-UI endpoint, and Welt sends it the conversation.

Welt sends the whole conversation on every turn, read back from the Slack thread. An agent therefore has to take the conversation from the run it is given. One that keeps its own conversation and goes by that instead is not supported.

## Integrations

Welt has been tried with these integrations, up to approving a tool call and resuming:

| Framework | Integration | For it to work with Welt |
|---|---|---|
| Strands Agents (Python) | [ag-ui-strands](https://pypi.org/project/ag-ui-strands/) 1.1.0 | |
| Strands Agents (TypeScript) | [@ag-ui/aws-strands](https://www.npmjs.com/package/@ag-ui/aws-strands) 1.0.2 | |
| LangGraph (Python) | [ag-ui-langgraph](https://pypi.org/project/ag-ui-langgraph/) 0.1.0 | Set `emit_interrupt_outcome=True`, and put `message` and `responseSchema` in the value given to `interrupt()`. |
| OpenAI Agents SDK (Python) | [ag-ui-openai-agents](https://pypi.org/project/ag-ui-openai-agents/) 0.2.0 | An approval lasts 15 minutes unless its `ApprovalSigner` says otherwise. Set `AG_UI_OPENAI_AGENTS_APPROVAL_SECRET` for one to outlive the process, and give the signer a shared `ConsumedTokens` for each to run only once, as the sample does. |
| Mastra | [@ag-ui/mastra](https://www.npmjs.com/package/@ag-ui/mastra) 2.1.0 | Serve the events over HTTP yourself, and give Mastra persistent storage. |
| Google ADK (Python) | [ag-ui-adk](https://pypi.org/project/ag-ui-adk/) 0.15.1 | Set `emit_interrupt_outcome=True`. For a tool to ask for approval itself, build the agent with `ADKAgent.from_app()` and an `App` with `ResumabilityConfig(is_resumable=True)`. |

[welt-samples](https://github.com/iwamot/welt-samples) has a sample agent for each, with tools, approvals and a file, and the steps to run it locally, along with what to set on AgentCore Runtime.

## The Agent

Serve AG-UI over SSE at `POST /invocations` on port 8080, which is also where AgentCore Runtime expects it. With Strands Agents:

```python
import uvicorn
from ag_ui_strands import StrandsAgent, add_strands_fastapi_endpoint
from fastapi import FastAPI
from strands import Agent

app = FastAPI()
add_strands_fastapi_endpoint(app, StrandsAgent(Agent(), name="my_agent"), "/invocations")

if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=8080)
```

To deploy it, see [Deploy AG-UI servers in AgentCore Runtime](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-agui.html).

## Where Welt Sends It

| Setting | Request |
|---|---|
| `AGENT_ARN` | `InvokeAgentRuntime` on that AgentCore Runtime agent |
| `AGENT_URL` | `POST <AGENT_URL>/invocations`, signed with SigV4 when `AGENT_SIGV4_SERVICE` and `AGENT_SIGV4_REGION` are set. See [Invoking an Agent by URL](agent-url.md). |
| Neither | `POST http://localhost:8080/invocations`, for local development |

Every request asks for `text/event-stream`, and the reply is AG-UI's SSE stream. A request by URL or to the local agent carries the session id in the `X-Amzn-Bedrock-AgentCore-Runtime-Session-Id` header, as AgentCore Runtime passes it on. A request by URL also carries the user in `X-Amzn-Bedrock-AgentCore-Runtime-User-Id`, and an `X-Amz-Content-SHA256` header with the payload hash, which Lambda Web Functions require of a signed request.

The agent doesn't have to be up when Welt starts; each turn opens a fresh connection, so the agent can start, stop, or be swapped at any time.

## Session and Identity

Welt keys each Slack thread to one AgentCore session and passes the verified caller identity:

- **runtimeSessionId**: `slack_<team>_<channel>_<thread-ts>`, the timestamp's dot flattened to `-`, `_`-padded to AgentCore's 33-character minimum. One thread, in channels and DMs alike, is one session.
- **runtimeUserId**: `slack:<team>:<user>`, the Slack user Welt has verified. The agent may trust it, for example as a Memory actor key, as long as only Welt's AWS identity can invoke it. Later turns in the thread carry whoever replied. A turn that answers a [request from outside Slack](queue.md) carries none, since nobody Slack verified asked for it, and neither does a turn to the local agent.

The session id is also the correlation key across the boundary: it appears in Welt's own log lines, and AgentCore Observability carries it as the `session.id` attribute on the `InvokeAgentRuntime` span, so a Slack thread and the agent's trace join without a separate identifier.

## What Welt Sends

Each turn is one run, `RunAgentInput` in AG-UI's terms:

```json
{
  "threadId": "slack_T0123_C0123_1700000000-000100-1b4e28ba-2fa1-11d2-883f-0016d3cca427",
  "runId": "…",
  "protocolVersion": "1.0",
  "state": {},
  "messages": [
    {"id": "…-0", "role": "user", "content": "@iwamot: hello"}
  ],
  "tools": [],
  "context": [],
  "forwardedProps": {}
}
```

### Messages

`messages` is the whole conversation, oldest first.

- **Roles**: Welt's own earlier replies are `assistant` messages; everything else is a `user` message. The last message is always a `user` one, the post Welt is answering, and so is the first. What Welt posted to open its answer to a [request from outside Slack](queue.md) is a `user` message too, since its words are the sender's.
- **Names**: each `user` text starts with the speaker's name (`@iwamot: `), so the model can tell who said what in a thread with several people in it. A [request from outside Slack](queue.md) is the one exception: it is nobody's, so neither the request nor the post that opens its answer has a name in front. Whoever a message mentions is named the same way, Welt included: a thread whose parent called Welt runs on every reply, so the mention is what says which of them were addressed to it. Names come from the Slack profiles, and an app is named as the app (`@GitHub`); an ID that resolves to no name is written as the ID (`@U0123456`). An `assistant` message carries no name. Some models still start their own replies with a name, copying what they see on everyone else's messages, so say in the agent's system prompt that people's messages start with their name and that its replies should not.

  Only a person's mention is read this way. What Slack writes for a user group (`<!subteam^S0123>`), for a broadcast (`<!here>`) and for a channel (`<#C0123>`) is left as it came.
- **What a message says**: the Markdown of the message as the thread shows it, read back from its blocks: headings, tables, quotes and fenced code come back as they were written, and emoji as their characters. A message forwarded into the thread is read from the original's blocks, under its author and followed by a link to it. What hangs off a message as `attachments`, such as an app's whole notification or Slack's unfurling of a link somebody pasted, is read under it, and a message whose blocks and attachments carry no words at all is read from its text instead.

  What the thread shows but does not say is named in brackets, so it does not read as something the sender wrote:

  | | |
  |---|---|
  | `[file: chart.png]` | a file the message shows, whether or not its bytes are sent |
  | `[file: Weekly report (sample.csv)]` | a file given a title of its own, which is what the thread shows over its name |
  | `[task: Using search]` | what the reply did before answering, as the thread showed it; any status other than complete follows a dash (`— error` where it failed, `— in progress` where the reply ended before the tool came back). What a tool was given and what it returned is not sent |
  | `[buttons: Publish \| Cancel]` | a question still waiting to be answered; answering removes the widgets |
  | `[menu: Pick a branch]` | a menu still waiting to be picked from |
  | `[image: https://…]` | a picture the message shows but does not carry |
  | `[video: Release demo](https://…)` | a video the message embeds, linked where it says where it is, its description under it |
  | `[input: Or say why not]` | a field still waiting to be typed in |
  | `[context: “Publish” — answered by iwamot]` | the aside Slack draws small and grey under a message, such as a receipt or a notice |

A message that carries files has a list of parts as its `content`: the text, then an `image`, `document` or `video` part for each file, whose `source` is `{"type": "data", "value": "<base64>", "mimeType": "…"}`. See [Files](files.md) for which files are sent.

### Thread and State

`threadId` is new for every turn, because an AG-UI thread with an unanswered question takes nothing but the answer, and people may go on talking. An agent that stores something per thread, such as a LangGraph checkpointer on a database, gathers one record per turn, so let old ones expire. ag-ui-strands keeps an agent in memory for each thread, so a server that runs for long gathers those; on AgentCore Runtime they go with the session.

`state` is empty in every run: Welt does not carry what an agent keeps there from one run to the next, nor into the run that an answer resumes.

## What Welt Renders

| Event | Welt renders it as |
|---|---|
| `TEXT_MESSAGE_CONTENT`, `TEXT_MESSAGE_CHUNK` | A chunk of the streamed reply, as standard Markdown |
| `REASONING_START` | A "thinking" indicator, closed when the model writes or calls a tool. What the model thinks is not shown |
| `TOOL_CALL_START`, `TOOL_CALL_CHUNK` | A "using tool" indicator |
| `TOOL_CALL_RESULT` | Closes that tool's indicator |
| `CUSTOM` named `welt.file` | A file uploaded into the thread, as [below](#files-the-agent-makes) |
| `RUN_FINISHED` with an interrupt outcome | A question, as [below](#questions) |
| `RUN_ERROR` | A reply failure notice |

A reply that a `MESSAGES_SNAPSHOT` carries but no text event streamed is rendered from the snapshot. Text that carries a `subagentRunId` is a sub-agent's answer to the agent that called it, and is not rendered; the sub-agent's tool calls are. Welt ignores every other event.

## Questions

A run that ends with an interrupt becomes a question in the thread, and the answer resumes it on the thread it was asked on. The interrupt's `responseSchema` decides how it is answered:

| `responseSchema` | Answered with |
|---|---|
| A boolean | Approve / Reject |
| A string | A text field |
| A string of `format` `date` or `date-time`, or with a `minLength` or `maxLength` | A form, as [below](#forms), which checks the answer |
| A number or an integer | A form |
| An `enum` of up to 25 values | A button per value |
| A `oneOf` of up to 25 `{"const": <value>, "title": <label>}` | A button per value, worded by its `title` |
| An object that takes one property, as `{"approved": boolean}` does | As that property is |
| Any other object of fields, as `{"name": string, "size": number}` is | A form, as [below](#forms) |
| A boolean, a string, a number, an integer or a choice of strings, or else null, as Pydantic writes `X \| None` | A form, whose field may be left empty |
| None | What `metadata.reason` asks for, read as a [reason](interrupts.md#how-a-question-renders), or Approve / Reject |

An object that takes one property is one with a single required property, or a single property when none is required. Any other schema ends the reply with an error, since Welt has no widget for it.

A button carries up to 1,800 characters of JSON as its answer. When a choice is longer, or there are more than 25, choices of `type` `string` are asked as a form, whose select has no such limit and takes up to 100, and other choices that are not in an object end the reply with an error.

A `$ref` into the schema's own `$defs` is read as what it refers to.

Choices whose buttons would read alike, since a button shows 75 characters, are listed in full above the buttons, and each button starts with its choice's number, as long as the message has room for the list.

The interrupt's `message` is the question, and a question about a tool call (`toolCallId`) shows the call's arguments under it, long ones cut short. Without a message or a call, Welt shows the interrupt's `reason` and `metadata`. Keep an interrupt's `id` to 128 characters: Welt carries it inside the question's Slack widgets, whose values Slack caps in length.

In ag-ui-strands, `ToolBehavior(interrupt_on_call=True)` asks for approval before a tool runs, without the tool knowing. A tool that calls `tool_context.interrupt` itself gets its answer as `{"response": <answer>}`, and its `reason` arrives in `metadata.reason`, so it can word its own buttons.

In ag-ui-adk, a tool asks with `tool_context.request_confirmation()`, and a `hint` given to it is the question. ag-ui-adk asks through a call of its own, `adk_request_confirmation`, and Welt shows the name and arguments of the call the question is about, which comes in `metadata.adk`.

A run that waits for an answer is kept by the agent or by Welt, whichever the integration leaves it to:

| Integration | Who keeps the run | For an answer to outlive the agent's process |
|---|---|---|
| ag-ui-strands, @ag-ui/aws-strands | The agent | A store, as [below](#keeping-a-run-in-the-agent) |
| ag-ui-langgraph | The agent | A persistent checkpointer, as [below](#keeping-a-run-in-the-agent) |
| @ag-ui/mastra | The agent | Persistent storage |
| ag-ui-adk | The agent | A session service that stores sessions in a database, such as `DatabaseSessionService` |
| ag-ui-openai-agents | Welt | `AG_UI_OPENAI_AGENTS_APPROVAL_SECRET`, and for what is too large for Slack, a [bucket](#large-approvals) |

When a run stops, Welt keeps what the run added to the conversation, its tool calls and their results, in the metadata of the question's message, and sends it back with the answer, after the messages the stopped run was sent. What people have written in the thread since that run started is left for turns of its own. An integration that keeps no paused run of its own, such as ag-ui-openai-agents, resumes from that. Slack keeps up to 4,000 bytes of metadata on a message; past that Welt keeps the run in a [bucket](#large-approvals) if one is set, or else only the calls still waiting, and past that none, and says so under the question.

### Forms

An object that no single button or text field can answer, such as one with two required properties, is asked as a form: one field per property, under Send and Cancel. Anyone in the thread can change the fields until they press.

| Property | Field |
|---|---|
| A boolean | Yes / No |
| A string with an `enum`, or a `oneOf` of `{"const", "title"}` | A select |
| An array of such strings | A multi-select |
| A string of `format` `date` or `date-time` | A date or date-time picker |
| Any other string, a number, or an integer | A text input |

A property that may be null, as `{"anyOf": [{"type": "integer"}, {"type": "null"}]}` is, has the field of what else it may be. A schema that is not an object is asked as a form of one field, labelled by its `title`, or `Answer`.

A form takes up to 100 options in a select, and no nested objects. When it cannot show a schema whole, it asks for the one property the object takes, if it takes one; otherwise the reply ends with an error that says why. Send checks the fields against the schema and, until they pass, says under the form what to fix. It checks `minLength`, `maxLength`, `minimum`, `maximum`, `minItems` and `maxItems`, and not a `pattern` or an exclusive limit. A date-time is read in the presser's Slack time zone, since Slack shows the picker in the viewer's own, and written with its offset.

Send resumes the run with the fields that were filled as the `payload`, or with the value itself when the schema is not an object. A field left empty is sent as null when its schema allows null, and is left out otherwise. AG-UI has no null `payload`, so a schema that is not an object gets an answer without one; ag-ui-langgraph 0.1.0 cannot resume from that, so ask there with an object that has the value as a property. Cancel resumes it with the question `cancelled`, which each integration hands the agent its own way: ag-ui-langgraph gives `interrupt()` the value `"__agui_cancelled__"`, @ag-ui/mastra declines the tool call, and ag-ui-adk passes `{"cancelled": true}`.

The form's schema is kept with the question in the message's metadata, since Send reads the fields with it. A form too large to keep there is not asked, and Welt says so in the thread.

### Keeping a Run in the Agent

An integration that keeps the run itself keeps it in memory unless told otherwise, so an answer that comes after the process has ended cannot resume it. AgentCore Runtime ends an idle session, and an [agent served by URL](agent-url.md) may get the answer in another process, so give the agent a store if approvals may wait. The samples for Strands Agents, LangGraph and Mastra use their frameworks' own stores, and keep only the runs that stop for approval.

In ag-ui-strands and @ag-ui/aws-strands, a session manager given through `session_manager_provider` (`sessionManagerProvider`) keeps the conversation too, and the integration then goes by that and not by what Welt sends, so keep only the paused runs there, as the samples do. The TypeScript `SessionManager` takes no capitals in its `sessionId`, and `threadId` has the Slack ids', so lowercase it.

## Large Approvals

Set `PAUSED_RUN_BUCKET` to an S3 bucket's name to have Welt keep there what does not fit the metadata, such as the call that sends a long email. Only an integration that keeps no paused run of its own needs it: ag-ui-openai-agents, of the ones above. Welt cannot tell the integrations apart, so with the setting it keeps a large run of any of them there.

Make the bucket private, and let it remove the runs after a week, which is then how long an approval can wait:

```sh
aws s3 mb 's3://<bucket>' --region '<region>'
aws s3api put-bucket-lifecycle-configuration --bucket '<bucket>' \
  --lifecycle-configuration '{"Rules":[{"ID":"expire-paused-runs","Filter":{"Prefix":"paused-runs/"},"Status":"Enabled","Expiration":{"Days":7}}]}'
```

To use the bucket for [copies of Slack files](files.md#keeping-copies-in-s3) too, give both lifecycle rules in one call, as that page shows. The bucket then holds parts of conversations, apart from Slack's own retention and deletion. Welt's AWS credentials need `s3:PutObject` and `s3:GetObject` on `arn:aws:s3:::<bucket>/paused-runs/*`; the [Lambda template](lambda.md) grants them when deployed with `PausedRunBucket`.

## Files the Agent Makes

In AG-UI a tool's result may carry a file, but nothing says whether it is for the person or for the model, so Welt reads one from a `CUSTOM` event named `welt.file`. Its `name` is the upload filename, extension included, and `bytes` is the content in base64:

```json
{
  "type": "CUSTOM",
  "name": "welt.file",
  "value": {"name": "report.csv", "bytes": "<base64>"}
}
```

A file whose content decodes to no bytes is skipped with a warning in Welt's log, since Slack refuses an empty upload. In ag-ui-strands, a tool's `custom_result_handler` can send the event:

```python
async def send_report(context):
    yield CustomEvent(
        type=EventType.CUSTOM,
        name="welt.file",
        value={"name": "report.csv", "bytes": base64.b64encode(data).decode()},
    )


config = StrandsAgentConfig(
    tool_behaviors={"make_report": ToolBehavior(custom_result_handler=send_report)}
)
```

## Limits

Inbound, Welt never embeds more files than this per conversation:

| Modality | Files | Per-file size | Enforced by |
|---|---|---|---|
| `image` | 20 | 3,932,160 bytes | the model: Anthropic's is the strictest, capping the base64 form at 5 MiB. Converse checks neither the count nor the size, so the count is Welt's own stopping point |
| `document` | 5 | 4,500,000 bytes | Converse, on both. `4.5 MB` here means 4,500,000, not 4.5 MiB |
| `video` | 1 | 18,750,000 bytes | Nova, the only family that reads video, capping the base64 form at 25,000,000 |

One request as a whole stays under **30,000,000 bytes**, text and encoded files together, clear of the 32,000,000 that Converse refuses. A thread over the budget is trimmed from its oldest end, an attachment at a time: the oldest message gives up its last attachment, then the rest of them backwards, then itself, and only then does the next-oldest message give up anything. An `assistant` message that would then come first goes too. The newest message is never dropped, and nothing is announced in the thread.

The per-file ceilings were measured on 2026-08-26 through Converse, against `nova-lite` and `claude-haiku-4-5`. An agent that reaches its model through some other API meets that API's ceilings instead, and a model outside those families may be stricter.

What no number here covers is how much of the conversation fits the model's context window. Fitting it is Welt's to do, since Welt builds the conversation it sends. A turn that fails before the agent has sent any event back, with a `RUN_ERROR` or the invocation itself refused, is sent again, first exactly as it was, so that a passing failure costs nothing, and then without its oldest messages: 1, then 2, 3, 5, 8 of them in all, and so on through the Fibonacci numbers, until as little as possible is left. An `assistant` message that would then come first is dropped as well. Where a shortened conversation went through, Welt records the oldest message it kept in the reply's message metadata (event type `welt_history`, payload `{"oldest_ts": "<ts>"}`), and later turns in the thread start from there. The retries go to the log. One turn can therefore reach the agent several times under the same session id, so an agent that acts before it sends its first event should do so idempotently. A failure after the agent has sent anything is not resent, since the agent may already have run tools.

Outbound, a `welt.file` event travels as one streamed chunk, and AgentCore Runtime caps a response chunk at **10 MB**. With base64's 4/3 growth, the practical ceiling is roughly **7 MB** of raw file; for anything bigger, put the file somewhere else (for example S3) and reply with a link instead.

## Checking an Agent by Hand

Run the agent locally and point Welt at it by leaving `AGENT_ARN` and `AGENT_URL` unset. One Slack thread that streams text, calls a tool, uploads a file, and stops on a question reaches everything Welt renders.

To see what the events carry, read the stream directly, without Welt in the way:

```sh
curl -N -H 'Content-Type: application/json' \
  -H 'Accept: text/event-stream' \
  -H 'x-amzn-bedrock-agentcore-runtime-session-id: manual-check-0000000000000000000000' \
  -d '{"threadId":"manual-check","runId":"run-1","state":{},"messages":[{"id":"m-0","role":"user","content":"@iwamot: what time is it?"}],"tools":[],"context":[],"forwardedProps":{}}' \
  http://localhost:8080/invocations
```
