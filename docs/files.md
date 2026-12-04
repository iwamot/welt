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

### Keeping copies in S3

Welt sends the agent the whole thread on every reply, so it downloads a thread's files again each time. Set `FILE_BUCKET` to an S3 bucket's name to have Welt keep a copy of each file there and download it only once. Files whose content can change without a new file ID, such as snippets, still come from Slack every time. A file deleted in Slack leaves the thread, so its copy is no longer sent.

Make the bucket private, and let it remove the copies after a week:

```sh
aws s3 mb 's3://<bucket>' --region '<region>'
aws s3api put-bucket-lifecycle-configuration --bucket '<bucket>' \
  --lifecycle-configuration '{"Rules":[{"ID":"expire-slack-files","Filter":{"Prefix":"slack-files/"},"Status":"Enabled","Expiration":{"Days":7}}]}'
```

The same bucket can also be the `PAUSED_RUN_BUCKET` for [large approvals](ag-ui.md#large-approvals). `put-bucket-lifecycle-configuration` replaces all of a bucket's rules, so give both rules in one call:

```sh
aws s3api put-bucket-lifecycle-configuration --bucket '<bucket>' \
  --lifecycle-configuration '{"Rules":[{"ID":"expire-paused-runs","Filter":{"Prefix":"paused-runs/"},"Status":"Enabled","Expiration":{"Days":7}},{"ID":"expire-slack-files","Filter":{"Prefix":"slack-files/"},"Status":"Enabled","Expiration":{"Days":7}}]}'
```

The bucket then holds copies of the files, apart from Slack's own retention and deletion. Welt keeps them under `slack-files/<team ID>/<file ID>/<file name>`. Its AWS credentials need `s3:PutObject` and `s3:GetObject` on `arn:aws:s3:::<bucket>/slack-files/*`, and `s3:ListBucket` on `arn:aws:s3:::<bucket>` for the prefix `slack-files/`, without which S3 answers a file not kept yet with an error that Welt logs. The [Lambda template](lambda.md) grants them when deployed with `FileBucket`.

A copy that cannot be read or kept is logged and costs only a download from Slack; it never fails or delays a reply.

## Output: agent files to the thread

A generated file arrives as one [`welt.file` event](ag-ui.md#files-the-agent-makes) on the reply stream, and Welt uploads it into the thread, where it appears alongside the streamed reply.

![An agent-generated image uploaded into the Slack thread alongside the streamed reply](images/file-upload.png)

**Size limit**: a generated file is capped by the stream's chunk ceiling — see [Limits](ag-ui.md#limits). For anything bigger, have the agent put the file somewhere else (for example S3) and reply with a link instead.
