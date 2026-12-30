# Interrupts

Welt supports human-in-the-loop pauses: an agent run can stop mid-way to ask for decisions, and Welt renders each pending question as buttons and/or a free-text field in the Slack thread. Once every question is answered, Welt resumes the run with the answers and it continues where it stopped.

```mermaid
sequenceDiagram
    participant P as People in the thread
    participant W as Welt
    participant A as Agent

    A-->>W: the run stops with one or more questions
    W-->>P: each question as buttons and/or a text field
    loop until every question is answered
        P->>W: press a button, or type and hit Enter
    end
    W->>A: resume the run with the answers
    A-->>W: the reply streams on as usual
```

Welt keeps no state of its own — the collection lives in the question message's metadata. A question is an AG-UI interrupt; [The Agent Side](ag-ui.md#questions) covers how one becomes a question, and how its answer goes back.

## How a question renders

An interrupt with a `responseSchema` gets the widgets that answer with what the schema asks for, as [The Agent Side](ag-ui.md#questions) lists. One without carries a `reason` in its `metadata` — any JSON value — and Welt decides the rendering purely from its shape:

| Reason shape | Rendering |
|---|---|
| The [structured shape](#the-structured-reason) | `message` as the body, plus the specified buttons and/or text field |
| A string | That string as the body |
| Anything else | Pretty-printed JSON in a code block |

A question that declared no widget of its own gets the default **Approve** / **Reject** buttons, so every question can be answered however its reason was written.

A structured reason carries `message` plus any of `approve` and `reject` (the two buttons Welt words and values itself), `options` (choice buttons the question words and values itself), and `input` (a free-text field) — or none of them, which renders the message as itself and leaves the answering to the default buttons. A key's presence asks for its widget; its value says how that widget looks. [The Structured Reason](#the-structured-reason) defines every field; the shapes look like this:

```json
{
  "message": "Deploy to prod?",
  "approve": {"label": "Deploy"},
  "reject": {"label": "Cancel"}
}
```

```json
{
  "message": "Deploy to prod?",
  "options": [
    {"value": "canary", "label": "Canary first", "style": "primary"},
    {"value": "full", "label": "Full rollout"}
  ]
}
```

```json
{
  "message": "Which city should I check?",
  "input": {"label": "City"}
}
```

Widgets combine: buttons render above the field, `approve` and `reject` ahead of the question's own buttons, and whichever answer comes first settles the question — all of its widgets retire into the receipt together.

![A question with both widgets in a Slack thread: Approve and Cancel buttons above a free-text field](images/interrupt-question.png)


The default buttons answer with `true` (**Approve**, primary) and `false` (**Reject**, danger), and they are the only default — no other widget renders unasked. The values are booleans because a question reaches these buttons precisely when nothing declared what to send back, which usually means the code reading the answer is code the agent's author did not write: Strands' steering annotates the response `bool` and tests it for truthiness, and the default evaluator of its HumanInTheLoop intervention accepts `true` as approval. Deliberately no free-text field: a field the question never asked for would accept answers the asking side never offered (a typed `y` would read as approval to an evaluator, with no hint on screen that it means anything). A question that wants free text asks for it with the structured reason's `input`.

`approve` and `reject` answer with those same booleans, so a question whose decision is approval asks for them by name rather than declaring buttons of its own — the wording stays Welt's (overridable per question with `label` and `style`), and no agent-side vocabulary has to be invented for the answer.

An option declares whatever value its own agent reads, and a string is often the clearest one — `{"value": "Canary first"}` labels the button and answers with the same word. The defaults are booleans because they answer on behalf of a question that declared nothing, not because booleans are the preferred way to write an option.

The answer goes back as the interrupt's `payload`: a pressed button's value as it was declared, so a question offering `{"value": false}` is answered with `false`, not with `"false"`, and submitted text as a string.

Bodies — the structured `message` and the plain-string reason — render as standard Markdown, the same interpretation as the streamed reply text, so an agent formats a question the way it formats everything else. A stop's bodies share Slack's 12,000-character markdown budget, split evenly and clipped with an ellipsis. Fallback renderings guarantee only that the pause is visible and answerable; if you care how it looks, use the structured shape.

## The Structured Reason

A structured reason is a JSON object with `message` plus any of `approve`, `reject`, `options`, and `input` — a key's presence asks for its widget, and its value says how that widget looks:

```json
{
  "message": "Deploy to prod?",
  "approve": {"label": "Deploy"},
  "reject": {"label": "Cancel"},
  "options": [{"value": "later", "label": "Ask me later"}],
  "input": {"label": "Or tell me what to change", "multiline": false}
}
```

`approve` and `reject` are the two buttons Welt words and values itself: they answer with `true` and `false`, the same values the default buttons send. Their `label` and `style` default to Welt's own — `Approve` (primary) and `Reject` (danger) — and a reason may override either. Ask for both, one, or neither.

`options` are buttons the reason words and values itself. A pressed button answers with its `value` — any JSON value, and the answer arrives as the value it was declared as. The text submitted in the field answers with itself; whichever answer comes first settles the question. An option's `label` defaults to its `value` (rendered as JSON where the value is not text), and the field's to `"Answer"`. A default is taken by leaving the key out: a key carrying `null` is an omitted `label` or `style` only when the key is absent, since `null` is itself a value an option may declare.

Buttons render in one row, `approve` and `reject` ahead of the reason's own.

A reason carrying `message` alone declares no widget, and is answered by the default Approve / Reject buttons — the same buttons any reason without a widget gets, a plain string and any other JSON value included. A reason asking only for `input` has declared a widget and keeps its field alone, and one asking only for `approve` keeps that button alone.

Matching is all-or-nothing: one malformed field, one key beyond `message` / `approve` / `reject` / `options` / `input`, or a value Slack cannot render — an empty `message`, an `options` key with no options at all, more than 25 buttons across all of them, an option `value` whose JSON runs past 1800 characters, a `style` other than `primary` or `danger`, an option answering with the `true` or `false` a named decision already answers with — drops the whole reason to the fallback rendering, with no partial repair. Labels that overrun Slack's element caps are clipped instead, the way bodies are.

A button shows 75 characters of its label. When that leaves two buttons of a question reading alike, the question lists all of its choices in full above the buttons, numbered, and each button starts with its choice's number. Without room for the list in the message, the buttons stay as they are.

## Behavior details

- **Who can answer**: anyone who can see the thread — the trust boundary is channel membership. The answered question's widgets are replaced with a context-line receipt — `“answer” — answered by name` — carrying the button's label or the submitted text.

  ![The same question answered: the widgets replaced with the receipt “Approve” — answered by iwamot](images/interrupt-receipt.png)
- **Multiple questions**: one stop can carry several. Welt renders them all in one message and resumes only after every one is answered — there is no partial resume, since AG-UI resumes a run with the answers to all its questions at once. A resumed run may stop again; the round trip just repeats. The answers wait in the metadata of the questions' message, where Slack keeps up to 4,000 bytes; an answer that does not fit while other questions are open is not taken, and whoever gave it is told to answer the others first or shorten it. One message holds 50 blocks, and a question takes its body plus one block per widget, so a stop fits up to 25 questions, or 16 when each carries both buttons and a text field; a stop needing more is refused as a whole and the thread shows the reply failure notice.
- **Double answers**: an answered question loses its widgets, and a duplicate that slips in before they go (a double press, or a double Enter in the text field) is ignored. This holds within one Welt process. Two presses made at the same instant can reach different processes, with several replicas or on Lambda, and then both can go through: a duplicate can resume the run a second time, so an agent whose tools must not run twice should refuse a run it has already resumed. Of two answers to different questions one can be lost that way; its widgets stay visible, so just answer again.
- **Expiry**: Welt sets no deadline — an answer always just attempts the resume, and when the run can no longer continue, a notice appears under the questions. How long a run stays resumable is between the agent and its runtime. On AgentCore Runtime, the paused run lives in the session's compute, and the runtime's [lifecycle configuration](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-lifecycle-settings.html) stops that compute once the session has been idle for `idleRuntimeSessionTimeout` (default 15 minutes) or once the compute has lived for `maxLifetime` (default 8 hours). The session itself survives — the next invocation gets fresh compute and the thread carries on — but the run that was waiting for the answer went with the old one, so a question left open past the idle timeout cannot be resumed unless the agent keeps its paused state outside the compute. Deployers who need more time for approvals raise `idleRuntimeSessionTimeout` on the runtime. The [samples](https://github.com/iwamot/welt-samples) do: they keep the paused run in a store outside the compute, as [Keeping a Run in the Agent](ag-ui.md#keeping-a-run-in-the-agent) describes. An [agent served by URL](agent-url.md) has to, since nothing routes the answer to the environment that paused.
- **Notifications**: the question message carries a fixed plain-text summary that notifications and screen readers show in place of the blocks.
- **History**: the next turn's history carries the question and the answer it was given, read from the message as the thread shows it — so the agent can say what it asked and what was decided.
- **MCP elicitation is not supported.** Do not register an elicitation callback when your agent acts as an MCP client: Welt has no way to answer one, and the tool call would hang.
