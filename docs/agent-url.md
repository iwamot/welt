# Invoking an Agent by URL

Welt can invoke an agent served over HTTP outside AgentCore Runtime, such as on AWS Lambda Web Functions:

```text
Slack ↔ Welt ↔ HTTPS (signed with SigV4, or not) ↔ agent
```

Welt sends the same requests it sends a Runtime agent, as a `POST` to `<AGENT_URL>/invocations`, and reads the same SSE reply. An agent built on a welt-io adapter and the AgentCore SDK serves that surface wherever it runs, so the code that runs on AgentCore Runtime runs here unchanged.

## Before You Start

Wherever an agent runs outside AgentCore Runtime, nothing guarantees that the answers to an interrupt reach the environment that stopped for it. Lambda, for one, routes each request to whichever execution environment is free. An agent with approval tools therefore keeps an interrupted run outside its own memory, so that any environment can resume it. The [Strands example agent](https://github.com/iwamot/welt-io-strands/tree/main/examples/agent) keeps each one in an S3 bucket, named in its `SESSION_BUCKET` environment variable.

## Deploy the Agent

Follow the adapter example's README. For Lambda Web Functions, see the Strands example's [Deploy to AWS Lambda Web Functions](https://github.com/iwamot/welt-io-strands/tree/main/examples/agent#deploy-to-aws-lambda-web-functions) section. Its endpoint uses IAM authentication, and its request timeout is raised to 900 seconds, the most a Web Function request takes; the default of 30 seconds cuts off a longer reply mid-stream.

## Connect Welt

Remove `AGENT_ARN` and `AGENT_GATEWAY_URL` from Welt's `.env`, and set:

| Variable | Value |
| --- | --- |
| `AGENT_URL` | The agent's base URL. Welt adds `/invocations`. |
| `AGENT_SIGV4_SERVICE` | The service to sign requests for, when the agent sits behind IAM authentication: `lambda` for a Lambda Web Function. |
| `AGENT_SIGV4_REGION` | The region to sign requests for. |

For a Lambda Web Function endpoint:

```sh
AGENT_URL=https://<endpoint-id>.<shard>.lambda-web.<region>.on.aws
AGENT_SIGV4_SERVICE=lambda
AGENT_SIGV4_REGION=<region>
```

Leave both signing variables unset to send the requests unsigned, to an agent that needs no AWS authentication, such as one on a private network. Setting only one of them stops Welt at startup.

With signing, Welt uses its standard AWS credential chain. Grant Welt's AWS identity `lambda:InvokeWebFunctionEndpoint` on the Web Function's endpoints:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": "lambda:InvokeWebFunctionEndpoint",
      "Resource": "arn:aws:lambda:<region>:<account-id>:web-function/<function-name>/endpoint/*"
    }
  ]
}
```

Start Welt as described in the [Quick Start](../README.md#quick-start) or the [resident process guide](socket.md).

### Welt on AWS Lambda

The [SAM template](../template.yaml) takes the same settings as parameters: `AgentUrl`, `AgentSigv4Service` and `AgentSigv4Region`. Set `WebFunctionArn` to the Web Function's ARN, `arn:aws:lambda:<region>:<account-id>:web-function/<function-name>`, and the template grants the function `lambda:InvokeWebFunctionEndpoint` on its endpoints. See [Running Welt on AWS Lambda](lambda.md).

## What Welt Sends

Each request carries:

- `X-Amzn-Bedrock-AgentCore-Runtime-Session-Id`: the [session id](wire.md#session-and-identity) of the Slack thread, read by the AgentCore SDK as it is on Runtime.
- `X-Amzn-Bedrock-AgentCore-Runtime-User-Id`: the verified Slack user.
- `X-Amz-Content-SHA256`: the SHA-256 of the payload. Lambda Web Functions take the payload hash from this header and reject a signed request without it.

Welt retries a request the way it retries a Runtime invocation, until the reply stream opens, and never after, so reading part of a reply never sends the turn again. A reply that sends nothing for 60 seconds is treated as a stalled connection.

## Troubleshooting

- **403 from a Lambda Web Function**: check that `AGENT_SIGV4_SERVICE` is `lambda`, that `AGENT_SIGV4_REGION` is the endpoint's region, that Welt's credentials have not expired, and that its identity is allowed `lambda:InvokeWebFunctionEndpoint` on the endpoint.
- **An answer to an interrupt fails to resume**: the agent kept the interrupted run in memory, and the answer reached another environment. Keep interrupted runs outside the agent's memory, as the example agent does with S3.
