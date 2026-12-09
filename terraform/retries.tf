# Failed generation requests behind each error's Retry button; items expire after a day.
resource "aws_dynamodb_table" "retries" {
  name         = "ai-slop-retries"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "retry_id"

  attribute {
    name = "retry_id"
    type = "S"
  }

  ttl {
    attribute_name = "expires_at"
    enabled        = true
  }
}

# The bot stores a failed request; dispatch reads it to reopen the form.
resource "aws_iam_role_policy" "retries" {
  for_each = {
    dispatch = { role = aws_iam_role.dispatch.id, actions = ["dynamodb:GetItem"] }
    bot      = { role = aws_iam_role.bot.id, actions = ["dynamodb:PutItem"] }
  }
  name = "retries"
  role = each.value.role
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = each.value.actions
      Resource = aws_dynamodb_table.retries.arn
    }]
  })
}
