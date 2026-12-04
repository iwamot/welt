# Files

Welt supports file input and output: what people upload to the Slack thread reaches the agent as part of the conversation, and what the agent generates is uploaded back into the thread.

## Input: Slack uploads to the agent

Disabled by default. Set `FILE_INPUT_MODALITIES` to the modalities to accept:

```sh
FILE_INPUT_MODALITIES=image,document,video
```

Allow only the modalities your model accepts — see [supported foundation models](https://docs.aws.amazon.com/bedrock/latest/userguide/model-cards.html).

Welt downloads the files attached to the thread and embeds them into the conversation as `image`, `document` and `video` parts in base64, newest first, within the per-modality ceilings [Limits](ag-ui.md#limits) lists. [Messages](ag-ui.md#messages) shows the parts. ag-ui-strands reads a video only where its MIME type ends in the format's name, such as MP4 and WebM, and leaves out the others, MOV among them.

A file's name reaches the agent either way: one whose bytes are not embedded — a modality not allowed here, a file over its ceiling, or one trimmed by the payload budget — is still named in the conversation text, as `[file: chart.png]`.

## Output: agent files to the thread

A generated file arrives as one [`welt.file` event](ag-ui.md#files-the-agent-makes) on the reply stream, and Welt uploads it into the thread, where it appears alongside the streamed reply.

![An agent-generated image uploaded into the Slack thread alongside the streamed reply](images/file-upload.png)

**Size limit**: a generated file is capped by the stream's chunk ceiling — see [Limits](ag-ui.md#limits). For anything bigger, have the agent put the file somewhere else (for example S3) and reply with a link instead.
