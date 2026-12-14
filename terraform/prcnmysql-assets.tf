# Owner: platform
# Private S3 bucket for MySQL team presentation and release assets (slides,
# videos, PDFs). No public access: ACLs are disabled and all four public access
# blocks are on. Viewers read through the signed CloudFront distribution in
# prcnmysql-assets-cdn.tf.

locals {
  prcnmysql_assets_bucket = "prcnmysql-assets"
}

resource "aws_s3_bucket" "prcnmysql_assets" {
  bucket = local.prcnmysql_assets_bucket

  tags = merge(local.tags, {
    Name      = local.prcnmysql_assets_bucket
    component = "prcnmysql-assets"
  })

  # The org tagger adds the creator tags after the create, not Terraform.
  lifecycle {
    ignore_changes = [tags["PerconaCreatedBy"], tags["PerconaKeyCreatedBy"]]
  }
}

resource "aws_s3_bucket_ownership_controls" "prcnmysql_assets" {
  bucket = aws_s3_bucket.prcnmysql_assets.id

  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_public_access_block" "prcnmysql_assets" {
  bucket = aws_s3_bucket.prcnmysql_assets.id

  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "prcnmysql_assets" {
  bucket = aws_s3_bucket.prcnmysql_assets.id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "prcnmysql_assets" {
  bucket = aws_s3_bucket.prcnmysql_assets.id

  rule {
    id     = "abort-incomplete-uploads"
    status = "Enabled"

    filter {
      prefix = ""
    }

    abort_incomplete_multipart_upload {
      days_after_initiation = 1
    }
  }
}

data "aws_iam_policy_document" "prcnmysql_assets" {
  statement {
    sid       = "AllowCloudFrontRead"
    effect    = "Allow"
    actions   = ["s3:GetObject"]
    resources = ["${aws_s3_bucket.prcnmysql_assets.arn}/*"]

    principals {
      type        = "Service"
      identifiers = ["cloudfront.amazonaws.com"]
    }

    condition {
      test     = "StringEquals"
      variable = "AWS:SourceArn"
      values   = [aws_cloudfront_distribution.prcnmysql_assets.arn]
    }
  }

  statement {
    sid       = "DenyInsecureTransport"
    effect    = "Deny"
    actions   = ["s3:*"]
    resources = [aws_s3_bucket.prcnmysql_assets.arn, "${aws_s3_bucket.prcnmysql_assets.arn}/*"]

    principals {
      type        = "*"
      identifiers = ["*"]
    }

    condition {
      test     = "Bool"
      variable = "aws:SecureTransport"
      values   = ["false"]
    }
  }
}

resource "aws_s3_bucket_policy" "prcnmysql_assets" {
  bucket = aws_s3_bucket.prcnmysql_assets.id
  policy = data.aws_iam_policy_document.prcnmysql_assets.json

  depends_on = [aws_s3_bucket_public_access_block.prcnmysql_assets]
}
