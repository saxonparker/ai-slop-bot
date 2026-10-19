# Saved per-user generation defaults, keyed by Slack username like the usage and ledger tables.
resource "aws_dynamodb_table" "user_defaults" {
  name         = "ai-slop-user-defaults"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "user"

  attribute {
    name = "user"
    type = "S"
  }
}

# Dispatch prefills forms and saves the defaults form; the bot applies them to commands.
resource "aws_iam_role_policy" "user_defaults" {
  for_each = {
    dispatch = { role = aws_iam_role.dispatch.id, actions = ["dynamodb:GetItem", "dynamodb:PutItem"] }
    bot      = { role = aws_iam_role.bot.id, actions = ["dynamodb:GetItem"] }
  }
  name = "user-defaults"
  role = each.value.role
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = each.value.actions
      Resource = aws_dynamodb_table.user_defaults.arn
    }]
  })
}
