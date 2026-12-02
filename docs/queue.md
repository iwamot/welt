# Requests from Outside Slack

Anything that can send to an Amazon SQS queue can ask Welt to answer in a channel, without anyone mentioning it: a scheduled job, an alarm, another agent. Welt posts the opening of its answer, streams the agent's reply into the post's thread, and from there the thread is like any other — people reply in it without mentioning Welt.

## The Queue

Use a FIFO queue. Its message groups keep the requests for one thread in the order they were sent, and its deduplication drops a request sent twice: turn on content-based deduplication, or send a deduplication ID.

Welt answers one request in a message group at a time, and the next waits until it is done. Give requests that must follow one another the same group ID, such as the thread they continue, and give a request that starts a thread of its own an ID of its own, so it does not wait behind the others.

Give the queue a dead-letter queue with a `maxReceiveCount`, for requests that keep failing, such as one naming a channel Welt is not in.

## The Request

The message body is a JSON object:

```json
{
  "channel": "C0123ABCD",
  "text": "Summarize yesterday's issues in #dev.",
  "title": "Yesterday's issues",
  "thread_ts": "1796208575.627849"
}
```

| Field | Required | Meaning |
|---|---|---|
| `channel` | yes | The channel to answer in. Welt needs to be in it. |
| `text` | yes | What Welt is asked. The agent gets it as a message from nobody in particular: with no name in front, and no [`runtimeUserId`](wire.md#session-and-identity). |
| `title` | no | A heading for the opening post. |
| `thread_ts` | no | The thread to answer in. Without one, the answer starts a thread of its own at the top of the channel. |

The opening post is the title in bold, or the text as it came when there is no title, and it stays in the thread as one of Welt's own turns. Slack takes about 12,000 characters in one post, so give a longer text a title. The text itself goes to the agent whole, and only this once: it is not posted, so later turns in the thread read the opening post alone, which is just the title when there is one.

The agent gets the text with no name in front, where every message from a person has one, so an agent that may be asked this way should say in its system prompt how such a request arrives; the [example agents](https://github.com/iwamot/welt-io-strands/blob/main/examples/agent/main.py) show one way to put it.

To send one with the AWS CLI:

```sh
aws sqs send-message --queue-url '<queue-url>' \
  --message-group-id "$(uuidgen)" \
  --message-body '{"channel": "C0123ABCD", "title": "Open issues", "text": "Summarize the open issues in #dev."}'
```

A body that is not such an object is dropped and logged. A request whose opening could not be posted is left for the queue to deliver again; once the opening is posted, the request comes off the queue whether or not the reply succeeds, and a failed reply is reported in the thread as one to a mention is.

## Who Can Ask

Anyone who can send to the queue reaches the agent, so grant `sqs:SendMessage` only to what should. A request names no Slack user: whoever sends it is no one Slack has verified, so it reaches the agent as nobody's, and the reply appears in the thread once it is done rather than streaming for someone. People who reply in the thread afterwards are themselves, as in any thread.

## Socket Mode

Set `SQS_QUEUE_URL` to the queue's URL and restart Welt. It waits for requests on the queue and answers them as they arrive, several at a time. Welt's AWS credentials need `sqs:ReceiveMessage`, `sqs:DeleteMessage`, and `sqs:ChangeMessageVisibility` on the queue.

## Lambda

Deploy the [template](lambda.md) with `QueueArn` set to the queue's ARN. The function then takes the requests from the queue, one per invocation, and gets the permissions it needs. Set the queue's visibility timeout to at least 5,400 seconds, six times the function's timeout, as AWS recommends for a queue that triggers a function.
