# Node role: lets AWS Systems Manager reach the instance. That gives a shell
# without opening SSH to the world, and lets CI run the deploy script on the
# node without the k3s API being public.
data "aws_iam_policy_document" "ec2_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ec2.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "verdant_node" {
  name               = "verdant-node"
  assume_role_policy = data.aws_iam_policy_document.ec2_assume.json
}

resource "aws_iam_role_policy_attachment" "verdant_node_ssm" {
  role       = aws_iam_role.verdant_node.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"
}

resource "aws_iam_instance_profile" "verdant_node" {
  name = "verdant-node"
  role = aws_iam_role.verdant_node.name
}
