# ── IAM Roles ────────────────────────────────────────────────────────────────

data "aws_iam_policy_document" "lambda_assume_role" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

# Dispatch Lambda role: CloudWatch Logs + SNS publish
resource "aws_iam_role" "dispatch" {
  name               = "ai-slop-dispatch-role"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume_role.json
}

resource "aws_iam_role_policy_attachment" "dispatch_logs" {
  role       = aws_iam_role.dispatch.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

resource "aws_iam_role_policy" "dispatch_sns" {
  name = "sns-publish"
  role = aws_iam_role.dispatch.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = "sns:Publish"
      Resource = aws_sns_topic.ai_slop.arn
    }]
  })
}

# Bot Lambda role: CloudWatch Logs + S3 write
resource "aws_iam_role" "bot" {
  name               = "ai-slop-bot-role"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume_role.json
}

resource "aws_iam_role_policy_attachment" "bot_logs" {
  role       = aws_iam_role.bot.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

resource "aws_iam_role_policy" "bot_s3" {
  name = "s3-upload"
  role = aws_iam_role.bot.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect = "Allow"
      Action = ["s3:PutObject", "s3:GetObject"]
      Resource = [
        "arn:aws:s3:::dallepics/dalle/*",
        "arn:aws:s3:::dallepics/source-videos/*",
        "arn:aws:s3:::dallepics/thumbnails/*",
        "arn:aws:s3:::dallepics/emoji/*",
      ]
    }]
  })
}

resource "aws_iam_role_policy" "bot_dynamodb" {
  name = "usage-tracking"
  role = aws_iam_role.bot.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["dynamodb:PutItem", "dynamodb:Query", "dynamodb:Scan"]
      Resource = [
        aws_dynamodb_table.usage.arn,
        aws_dynamodb_table.ledger.arn,
      ]
    }]
  })
}

# ── Lambda Functions ─────────────────────────────────────────────────────────

resource "aws_lambda_function" "dispatch" {
  function_name = "ai-slop-dispatch"
  role          = aws_iam_role.dispatch.arn
  handler       = "ai_slop_dispatch.dispatch"
  runtime       = "python3.12"
  timeout       = 10
  # CPU scales with memory; 128 MB starved the cold start past Slack's 3s
  # slash-command ACK deadline. 512 MB ~4x the CPU and is still ~free at
  # this invocation volume.
  memory_size      = 512
  filename         = var.dispatch_zip_path
  source_code_hash = filebase64sha256(var.dispatch_zip_path)

  environment {
    variables = {
      AI_SLOP_SNS_TOPIC        = aws_sns_topic.ai_slop.arn
      TEXT_BACKEND            = var.text_backend
      IMAGE_BACKEND           = var.image_backend
      VIDEO_BACKEND           = var.video_backend
      HALL_OF_FAME_TABLE_NAME  = aws_dynamodb_table.hall_of_fame.name
      USER_DEFAULTS_TABLE_NAME = aws_dynamodb_table.user_defaults.name
      RETRIES_TABLE_NAME       = aws_dynamodb_table.retries.name
      SLACK_BOT_TOKEN          = var.slack_bot_token
      SLACK_SIGNING_SECRET     = var.slack_signing_secret
      SLACK_SIGNATURE_REQUIRED = tostring(var.paypal_live_enabled)
    }
  }
}

resource "aws_lambda_layer_version" "ffmpeg" {
  layer_name               = "ai-slop-ffmpeg"
  description              = "Pinned imageio-ffmpeg 0.6.0 decoder for gallery video thumbnails"
  filename                 = var.ffmpeg_zip_path
  source_code_hash         = filebase64sha256(var.ffmpeg_zip_path)
  compatible_runtimes      = ["python3.12"]
  compatible_architectures = ["x86_64"]
}

resource "aws_lambda_function" "bot" {
  function_name    = "ai-slop-bot"
  role             = aws_iam_role.bot.arn
  handler          = "ai_slop_bot.ai_slop_bot"
  runtime          = "python3.12"
  timeout          = 300
  memory_size      = 512
  filename         = var.bot_zip_path
  source_code_hash = filebase64sha256(var.bot_zip_path)
  layers           = [aws_lambda_layer_version.ffmpeg.arn]

  environment {
    variables = {
      TEXT_BACKEND                    = var.text_backend
      IMAGE_BACKEND                   = var.image_backend
      VIDEO_BACKEND                   = var.video_backend
      ANTHROPIC_API_KEY               = var.anthropic_api_key
      GOOGLE_API_KEY                  = var.google_api_key
      GROK_IMAGE_EDIT_TIMEOUT_SECONDS = tostring(var.grok_image_edit_timeout_seconds)
      OPENAI_API_KEY                  = var.openai_api_key
      OPENAI_IMAGE_EDIT_MODEL         = var.openai_image_edit_model
      OPENAI_IMAGE_MODEL              = var.openai_image_model
      OPENAI_ORGANIZATION             = var.openai_organization
      XAI_API_KEY                     = var.xai_api_key
      SLACK_BOT_TOKEN                 = var.slack_bot_token
      USAGE_TABLE_NAME                = aws_dynamodb_table.usage.name
      LEDGER_TABLE_NAME               = aws_dynamodb_table.ledger.name
      CONVERSATIONS_TABLE_NAME        = aws_dynamodb_table.conversations.name
      USER_DEFAULTS_TABLE_NAME        = aws_dynamodb_table.user_defaults.name
      RETRIES_TABLE_NAME              = aws_dynamodb_table.retries.name
      HALL_OF_FAME_TABLE_NAME         = aws_dynamodb_table.hall_of_fame.name
      GALLERY_MEDIA_TABLE_NAME        = aws_dynamodb_table.gallery_media.name
      VENMO_USERNAME                  = var.venmo_username
      ADMIN_USERS                     = var.admin_users
      PAYPAL_ENVIRONMENT              = "live"
      PAYMENTS_TABLE_NAME             = module.payments.table_name
      PAYMENTS_BASE_URL               = module.payments.base_url
      PAYMENTS_ENABLED                = tostring(var.paypal_live_enabled)
    }
  }
  lifecycle {
    precondition {
      condition     = !var.paypal_live_enabled || var.slack_signing_secret != ""
      error_message = "Live payments require SLACK_SIGNING_SECRET to authenticate credit recipients and admin commands."
    }
  }
}
