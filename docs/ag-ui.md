# Agents That Speak AG-UI

Welt can talk to an agent over [AG-UI](https://docs.ag-ui.com) instead of its own [wire](wire.md). Agent frameworks have AG-UI integrations of their own, so such an agent needs no welt-io adapter.

Set `AGENT_PROTOCOL` to `ag-ui`. Everything else about reaching the agent stays the same: `AGENT_ARN`, `AGENT_GATEWAY_URL`, `AGENT_URL`, or the local agent at `http://localhost:8080`. A [managed harness](harness.md) speaks neither protocol, so one ignores the setting.

Welt has been tried with these integrations, running locally, up to approving a tool call and resuming:

| Framework | Integration | For it to work with Welt |
|---|---|---|
| Strands Agents (Python) | [ag-ui-strands](https://pypi.org/project/ag-ui-strands/) 1.1.0 | |
| Strands Agents (TypeScript) | [@ag-ui/aws-strands](https://www.npmjs.com/package/@ag-ui/aws-strands) 1.0.2 | |
| LangGraph (Python) | [ag-ui-langgraph](https://pypi.org/project/ag-ui-langgraph/) 0.1.0 | Set `emit_interrupt_outcome=True`, and put `message` and `responseSchema` in the value given to `interrupt()`. |
| OpenAI Agents SDK (Python) | [ag-ui-openai-agents](https://pypi.org/project/ag-ui-openai-agents/) 0.2.0 | An approval lasts 15 minutes unless its `ApprovalSigner` says otherwise. Set `AG_UI_OPENAI_AGENTS_APPROVAL_SECRET` for one to outlive the process, and give the signer a shared `ConsumedTokens` for each to run only once, as the example does. |
| Mastra | [@ag-ui/mastra](https://www.npmjs.com/package/@ag-ui/mastra) 2.1.0 | Serve the events over HTTP yourself, and give Mastra persistent storage. |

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

[An example](https://github.com/iwamot/welt-io-strands/tree/main/examples/ag-ui) adds tools, approvals, and a file; there are ones for [Strands Agents in TypeScript](https://github.com/iwamot/welt-io-strands-ts/tree/main/examples/ag-ui), [LangGraph](https://github.com/iwamot/welt-io-langgraph/tree/main/examples/ag-ui), the [OpenAI Agents SDK](https://github.com/iwamot/welt-io-openai-agents/tree/main/examples/ag-ui), and [Mastra](https://github.com/iwamot/welt-io-mastra/tree/main/examples/ag-ui) too. To deploy it, see [Deploy AG-UI servers in AgentCore Runtime](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-agui.html).

## What Welt Sends

Each turn is one run, and its `messages` are the whole conversation, as on Welt's own wire: each person's text starts with their name (`@iwamot: `), and Welt's earlier replies are `assistant` messages. Tell the agent about the names in its system prompt, as the [wire contract](wire.md#messages--a-conversation-turn) describes.

Files people attach become `image`, `video` and `document` parts. ag-ui-strands reads a video only where its MIME type ends in the format's name, such as MP4 and WebM, and leaves out the others, MOV among them.

`threadId` is new for every turn, because an AG-UI thread with an unanswered question takes nothing but the answer, and people may go on talking. An agent that stores something per thread, such as a LangGraph checkpointer on a database, gathers one record per turn, so let old ones expire. ag-ui-strands keeps an agent in memory for each thread, so a server that runs for long gathers those; on AgentCore Runtime they go with the session. With `AGENT_MANAGES_HISTORY`, `threadId` is the Slack thread's [session id](wire.md#session-and-identity) instead, so the agent finds the history it keeps, and a question has to be answered before the thread goes on: Welt asks for the answer instead of passing a new message to the agent.

`state` is empty in every run: Welt does not carry what an agent keeps there from one run to the next, nor into the run that an answer resumes. To have tool results and state remembered, give the agent a store and set `AGENT_MANAGES_HISTORY`.

## Questions

A run that ends with an interrupt becomes a question in the thread, and the answer resumes it on the thread it was asked on. The interrupt's `responseSchema` decides how it is answered:

| `responseSchema` | Answered with |
|---|---|
| A boolean | Approve / Reject |
| A string | A text field |
| An `enum` of up to 25 values | A button per value |
| A `oneOf` of up to 25 `{"const": <value>, "title": <label>}` | A button per value, worded by its `title` |
| An object that takes one property, as `{"approved": boolean}` does | As that property is |
| None | What `metadata.reason` asks for, read like any [reason](interrupts.md#how-a-question-renders), or Approve / Reject |

An object that takes one property is one with a single required property, or a single property when none is required. Any other schema ends the reply with an error, since Welt has no widget for it.

The interrupt's `message` is the question, and a question about a tool call (`toolCallId`) shows the call's arguments under it, long ones cut short. Without a message or a call, Welt shows the interrupt's `reason` and `metadata`.

In ag-ui-strands, `ToolBehavior(interrupt_on_call=True)` asks for approval before a tool runs, without the tool knowing. A tool that calls `tool_context.interrupt` itself gets its answer as `{"response": <answer>}`, and its `reason` arrives in `metadata.reason`, so it can word its own buttons.

A run that waits for an answer is kept by the agent or by Welt, whichever the integration leaves it to:

| Integration | Who keeps the run | For an answer to outlive the agent's process |
|---|---|---|
| ag-ui-strands, @ag-ui/aws-strands | The agent | A store, as [below](#keeping-a-run-in-the-agent) |
| ag-ui-langgraph | The agent | A persistent checkpointer, as [below](#keeping-a-run-in-the-agent) |
| @ag-ui/mastra | The agent | Persistent storage |
| ag-ui-openai-agents | Welt | `AG_UI_OPENAI_AGENTS_APPROVAL_SECRET`, and for what is too large for Slack, a [bucket](#large-approvals) |

When a run stops, Welt keeps what the run added to the conversation, its tool calls and their results, in the metadata of the question's message, and sends it back with the answer. An integration that keeps no paused run of its own, such as ag-ui-openai-agents, resumes from that. Slack keeps up to 4,000 bytes of metadata on a message; past that Welt keeps the run in a [bucket](#large-approvals) if one is set, or else only the calls still waiting, and past that none, and says so under the question.

### Keeping a Run in the Agent

An integration that keeps the run itself keeps it in memory unless told otherwise, so an answer that comes after the process has ended cannot resume it. AgentCore Runtime ends an idle session, so give the agent a store if approvals may wait. The examples for Strands Agents ([Python](https://github.com/iwamot/welt-io-strands/tree/main/examples/ag-ui), [TypeScript](https://github.com/iwamot/welt-io-strands-ts/tree/main/examples/ag-ui)), [LangGraph](https://github.com/iwamot/welt-io-langgraph/tree/main/examples/ag-ui), and [Mastra](https://github.com/iwamot/welt-io-mastra/tree/main/examples/ag-ui) use their frameworks' own stores, and keep only the runs that stop for approval.

In ag-ui-strands and @ag-ui/aws-strands, a session manager given through `session_manager_provider` (`sessionManagerProvider`) keeps the conversation too, and the integration then goes by that and not by what Welt sends. Use it with `AGENT_MANAGES_HISTORY`, or keep only the paused runs, as the examples do. The TypeScript `SessionManager` takes no capitals in its `sessionId`, and `threadId` has the Slack ids', so lowercase it.

## Large Approvals

Set `PAUSED_RUN_BUCKET` to an S3 bucket's name to have Welt keep there what does not fit the metadata, such as the call that sends a long email. Only an integration that keeps no paused run of its own needs it: ag-ui-openai-agents, of the ones above. Welt cannot tell the integrations apart, so with the setting it keeps a large run of any of them there.

Make the bucket private, and let it remove the runs after a week, which is then how long an approval can wait:

```sh
aws s3 mb 's3://<bucket>' --region '<region>'
aws s3api put-bucket-lifecycle-configuration --bucket '<bucket>' \
  --lifecycle-configuration '{"Rules":[{"ID":"expire-paused-runs","Filter":{"Prefix":"paused-runs/"},"Status":"Enabled","Expiration":{"Days":7}}]}'
```

The bucket then holds parts of conversations, apart from Slack's own retention and deletion. Welt's AWS credentials need `s3:PutObject` and `s3:GetObject` on `arn:aws:s3:::<bucket>/paused-runs/*`; the [Lambda template](lambda.md) grants them when deployed with `PausedRunBucket`.

## Files the Agent Makes

In AG-UI a tool's result may carry a file, but nothing says whether it is for the person or for the model, so Welt reads one from a `CUSTOM` event named `welt.file`, whose value is the [`file`](wire.md#file) of Welt's own wire:

```json
{
  "type": "CUSTOM",
  "name": "welt.file",
  "value": {"name": "report.csv", "bytes": "<base64>"}
}
```

In ag-ui-strands, a tool's `custom_result_handler` can send it:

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
