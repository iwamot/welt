# Routing a Runtime through AgentCore Gateway

Welt can invoke a Runtime through an IAM-authenticated AgentCore Gateway:

```text
Slack ↔ Welt ↔ AgentCore Gateway ↔ Runtime
```

The Gateway's HTTP Runtime target forwards the agent's requests and SSE replies, so Welt addresses it as an [agent served by URL](agent-url.md), with requests signed for `bedrock-agentcore`.

## Create the Gateway

Deploy an agent to AgentCore Runtime first, such as one of the [samples](https://github.com/iwamot/welt-samples). Use its Runtime ARN and region for the following commands. The [CloudFormation template](../examples/gateway/template.yaml) creates an IAM-authenticated Gateway, a target named `agent`, and a role allowed to invoke that Runtime. The target forwards the Runtime session and user ID headers.

```sh
aws cloudformation deploy \
  --region <runtime-region> \
  --stack-name welt-gateway-example \
  --template-file examples/gateway/template.yaml \
  --capabilities CAPABILITY_IAM \
  --parameter-overrides RuntimeArn=<runtime-arn>

aws cloudformation describe-stacks \
  --region <runtime-region> \
  --stack-name welt-gateway-example \
  --query 'Stacks[0].Outputs' \
  --output table
```

The `RuntimeQualifier` parameter selects the Runtime endpoint, defaulting to `DEFAULT`. The Gateway target decides where requests go, so change its Runtime ARN and endpoint to change the destination.

## Connect Welt

Remove `AGENT_ARN` from Welt's `.env` and set:

```sh
AGENT_URL=https://<gateway-id>.gateway.bedrock-agentcore.<region>.amazonaws.com/agent
AGENT_SIGV4_SERVICE=bedrock-agentcore
AGENT_SIGV4_REGION=<region>
```

`AGENT_URL` is the `AgentUrl` stack output, ending in `/agent`, and `AGENT_SIGV4_REGION` is the Gateway's region, which must be the Runtime's. Welt sends a signed POST to `<AGENT_URL>/invocations`, carrying the Runtime session and verified Slack user ID headers, with streaming replies, files and questions as on a direct invocation.

Grant Welt's AWS identity `bedrock-agentcore:InvokeGateway` on the `GatewayArn` stack output. The Gateway role invokes the Runtime with its own permissions.

Start Welt as described in the [Quick Start](../README.md#quick-start) or [resident process guide](socket.md).

### Welt on Lambda

Deploy Welt's `template.yaml` following the [Lambda guide](lambda.md), with these parameters for the agent:

| Parameter | Value |
| --- | --- |
| `AgentUrl` | The `AgentUrl` stack output |
| `AgentSigv4Service` | `bedrock-agentcore` |
| `AgentSigv4Region` | The Gateway's region |
| `GatewayArn` | The `GatewayArn` stack output |

The template grants the function `bedrock-agentcore:InvokeGateway` on that Gateway.

## Verify the Connection

In Slack, ask the agent to call a tool and return a file. For an agent with approval tools, ask for an action requiring approval, then answer its question and check that the same run resumes. Check both approval and rejection.

To confirm traffic reaches the Gateway, open CloudWatch metrics in its region and select `AWS/Bedrock-AgentCore`, `Invocations`, the Gateway ARN as `Resource`, `InvokeGateway` as `Operation`, and `HTTP` as `Protocol`. View the sum over one-minute periods. See [Gateway metrics](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/observability-gateway-metrics.html).

## Remove the Gateway

To invoke the Runtime directly, set `AGENT_ARN`, remove `AGENT_URL`, `AGENT_SIGV4_SERVICE` and `AGENT_SIGV4_REGION`, and restart Welt. On Lambda, supply `AgentArn` and deploy with `AgentUrl`, `AgentSigv4Service`, `AgentSigv4Region` and `GatewayArn` empty. Then delete the Gateway stack:

```sh
aws cloudformation delete-stack \
  --region <runtime-region> \
  --stack-name welt-gateway-example

aws cloudformation wait stack-delete-complete \
  --region <runtime-region> \
  --stack-name welt-gateway-example
```

See [AWS's HTTP Runtime target documentation](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-target-http-runtime.html) for Gateway configuration and routing.
