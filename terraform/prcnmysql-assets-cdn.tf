# Owner: platform
# CloudFront front door for the prcnmysql-assets bucket. A viewer needs a URL
# signed by the trusted key group, and CloudFront reads the private bucket
# through origin access control. The signing private key lives in Secrets Manager.

locals {
  prcnmysql_assets_host = "prcnmysql-assets.${var.route53_zone_name}"
}

data "aws_acm_certificate" "cd_wildcard" {
  domain      = "*.${var.route53_zone_name}"
  statuses    = ["ISSUED"]
  most_recent = true
}

data "aws_cloudfront_cache_policy" "caching_optimized" {
  name = "Managed-CachingOptimized"
}

resource "aws_cloudfront_public_key" "prcnmysql_assets_signer" {
  name    = "prcnmysql-assets-signer"
  comment = "Signs prcnmysql-assets download links"

  encoded_key = <<-EOT
    -----BEGIN PUBLIC KEY-----
    MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEAz8yAY71ueHcv9g0A6lOd
    2kYN25t1mu5D1jCmW71mD+icbel37WLpYk0Jjx78NZrA5rVgv8EjtFqbWr7xl0YH
    6dE25+df4MMaIihf/d3NaJUa2Cnvye6jgO+388QqDV+xBeigMXM8aFRRO0629I/D
    87xwVKllmhgHqQGFIgkA39PchWyVJgV1NTYgFzHfqRWTJSpIPynDgggoeF7M/bxe
    yliI0TjFxDpKyp+T6WDdMYYRkwdLzuGV3uF6uMHk23vfKmjYKwcQkNcUBq4HwQrk
    yMQz7YYx9XsX/8Yf8tXgOPK3Md4zZyR1HxpIGqMiAKYN+18j39/AL0a49c4NounV
    SwIDAQAB
    -----END PUBLIC KEY-----
  EOT
}

resource "aws_cloudfront_key_group" "prcnmysql_assets" {
  name    = "prcnmysql-assets"
  comment = "Trusted signers for prcnmysql-assets download links"
  items   = [aws_cloudfront_public_key.prcnmysql_assets_signer.id]
}

resource "aws_secretsmanager_secret" "prcnmysql_assets_signer" {
  name        = "${local.cluster_name}/prcnmysql-assets/cloudfront-signer"
  description = "PEM private key of the prcnmysql-assets-signer CloudFront public key. The value is set outside Terraform."

  tags = merge(local.tags, {
    component = "prcnmysql-assets"
  })

  # The org tagger adds the creator tags after the create, not Terraform.
  lifecycle {
    ignore_changes = [tags["PerconaCreatedBy"], tags["PerconaKeyCreatedBy"]]
  }
}

resource "aws_cloudfront_origin_access_control" "prcnmysql_assets" {
  name                              = "prcnmysql-assets"
  description                       = "CloudFront read access to the prcnmysql-assets bucket"
  origin_access_control_origin_type = "s3"
  signing_behavior                  = "always"
  signing_protocol                  = "sigv4"
}

# No WAF: every request needs a signed URL, and the static download path has
# nothing for web ACL rules to filter.
#trivy:ignore:AVD-AWS-0011
resource "aws_cloudfront_distribution" "prcnmysql_assets" {
  enabled         = true
  is_ipv6_enabled = true
  http_version    = "http2and3"
  comment         = "prcnmysql-assets signed downloads"
  aliases         = [local.prcnmysql_assets_host]
  price_class     = "PriceClass_All"

  origin {
    origin_id                = "prcnmysql-assets-s3"
    domain_name              = aws_s3_bucket.prcnmysql_assets.bucket_regional_domain_name
    origin_access_control_id = aws_cloudfront_origin_access_control.prcnmysql_assets.id
  }

  default_cache_behavior {
    target_origin_id       = "prcnmysql-assets-s3"
    viewer_protocol_policy = "redirect-to-https"
    allowed_methods        = ["GET", "HEAD"]
    cached_methods         = ["GET", "HEAD"]
    compress               = true
    cache_policy_id        = data.aws_cloudfront_cache_policy.caching_optimized.id
    trusted_key_groups     = [aws_cloudfront_key_group.prcnmysql_assets.id]
  }

  restrictions {
    geo_restriction {
      restriction_type = "none"
    }
  }

  viewer_certificate {
    acm_certificate_arn      = data.aws_acm_certificate.cd_wildcard.arn
    ssl_support_method       = "sni-only"
    minimum_protocol_version = "TLSv1.2_2021"
  }

  tags = merge(local.tags, {
    Name      = "prcnmysql-assets"
    component = "prcnmysql-assets"
  })

  # The org tagger adds the creator tags after the create, not Terraform.
  lifecycle {
    ignore_changes = [tags["PerconaCreatedBy"], tags["PerconaKeyCreatedBy"]]
  }
}

resource "aws_route53_record" "prcnmysql_assets" {
  for_each = toset(["A", "AAAA"])

  zone_id = data.aws_route53_zone.main.zone_id
  name    = local.prcnmysql_assets_host
  type    = each.key

  alias {
    name                   = aws_cloudfront_distribution.prcnmysql_assets.domain_name
    zone_id                = aws_cloudfront_distribution.prcnmysql_assets.hosted_zone_id
    evaluate_target_health = false
  }
}
