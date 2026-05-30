
import argparse
import boto3
from botocore.exceptions import ClientError
import ipaddress
import sys
import time
from dotenv import load_dotenv
import os

# Load environment variables from .env file
load_dotenv()

def validate_cidr(cidr: str) -> bool:
    """Validates a CIDR block string."""
    try:
        ipaddress.IPv4Network(cidr, strict=False)
        return True
    except ValueError:
        return False

def tag_spec(resource_type: str, name: str) -> list:
    """Returns a TagSpecification list for AWS resources."""
    return [{"ResourceType": resource_type, "Tags": [{"Key": "Name", "Value": name}]}]

def get_ec2_client(region: str = None):
    """Returns a boto3 EC2 client."""
    # Use the provided region, or fall back to the environment variable
    region_name = region or os.getenv("AWS_DEFAULT_REGION")
    if not region_name:
        print("[ERROR] AWS region not specified. Set it via --region or in the .env file.", file=sys.stderr)
        sys.exit(1)
    return boto3.client("ec2", region_name=region_name)

def create_infrastructure(args):
    """Creates the AWS infrastructure based on provided arguments."""
    # Step 1 – Validate CIDRs
    vpc_net = None
    try:
        if not validate_cidr(args.vpc_cidr):
            raise ValueError(f"Invalid VPC CIDR: {args.vpc_cidr}")
        if not validate_cidr(args.public_cidr):
            raise ValueError(f"Invalid Public Subnet CIDR: {args.public_cidr}")
        if not validate_cidr(args.private_cidr):
            raise ValueError(f"Invalid Private Subnet CIDR: {args.private_cidr}")

        vpc_net = ipaddress.IPv4Network(args.vpc_cidr)
        public_net = ipaddress.IPv4Network(args.public_cidr)
        private_net = ipaddress.IPv4Network(args.private_cidr)

        if not public_net.subnet_of(vpc_net):
            raise ValueError("Public CIDR is not a subnet of the VPC CIDR.")
        if not private_net.subnet_of(vpc_net):
            raise ValueError("Private CIDR is not a subnet of the VPC CIDR.")

    except ValueError as e:
        print(f"[ERROR] CIDR Validation Failed: {e}", file=sys.stderr)
        sys.exit(1)

    ec2 = get_ec2_client(args.region)
    resources = {}
    vpc_id = None

    try:
        # Step 2 – Create VPC
        vpc_response = ec2.create_vpc(
            CidrBlock=args.vpc_cidr,
            TagSpecifications=tag_spec("vpc", args.vpc_name)
        )
        vpc_id = vpc_response["Vpc"]["VpcId"]
        resources["VPC"] = vpc_id
        print(f"[+] VPC created: {vpc_id}")

        ec2.modify_vpc_attribute(VpcId=vpc_id, EnableDnsHostnames={"Value": True})

        waiter = ec2.get_waiter('vpc_available')
        waiter.wait(VpcIds=[vpc_id])
        time.sleep(2) # Allow propagation

        # Step 3 – Create Internet Gateway
        igw_response = ec2.create_internet_gateway(
            TagSpecifications=tag_spec("internet-gateway", f"{args.vpc_name}-igw")
        )
        igw_id = igw_response["InternetGateway"]["InternetGatewayId"]
        resources["IGW"] = igw_id
        ec2.attach_internet_gateway(InternetGatewayId=igw_id, VpcId=vpc_id)
        print(f"[+] IGW created and attached: {igw_id}")

        # Step 4 – Create Public Subnet
        public_subnet_response = ec2.create_subnet(
            VpcId=vpc_id,
            CidrBlock=args.public_cidr,
            TagSpecifications=tag_spec("subnet", f"{args.vpc_name}-public-subnet")
        )
        public_subnet_id = public_subnet_response["Subnet"]["SubnetId"]
        resources["Public Subnet"] = public_subnet_id
        print(f"[+] Public subnet created: {public_subnet_id}")

        # Step 5 – Create Private Subnet
        private_subnet_response = ec2.create_subnet(
            VpcId=vpc_id,
            CidrBlock=args.private_cidr,
            TagSpecifications=tag_spec("subnet", f"{args.vpc_name}-private-subnet")
        )
        private_subnet_id = private_subnet_response["Subnet"]["SubnetId"]
        resources["Private Subnet"] = private_subnet_id
        print(f"[+] Private subnet created: {private_subnet_id}")

        # Step 6 – Create Public Route Table
        public_rt_response = ec2.create_route_table(
            VpcId=vpc_id,
            TagSpecifications=tag_spec("route-table", f"{args.vpc_name}-public-rt")
        )
        public_rt_id = public_rt_response["RouteTable"]["RouteTableId"]
        resources["Public RT"] = public_rt_id
        ec2.create_route(
            RouteTableId=public_rt_id,
            DestinationCidrBlock="0.0.0.0/0",
            GatewayId=igw_id
        )
        ec2.associate_route_table(SubnetId=public_subnet_id, RouteTableId=public_rt_id)
        print(f"[+] Public route table created with internet route: {public_rt_id}")

        # Step 7 – Create Private Route Table
        private_rt_response = ec2.create_route_table(
            VpcId=vpc_id,
            TagSpecifications=tag_spec("route-table", f"{args.vpc_name}-private-rt")
        )
        private_rt_id = private_rt_response["RouteTable"]["RouteTableId"]
        resources["Private RT"] = private_rt_id
        ec2.associate_route_table(SubnetId=private_subnet_id, RouteTableId=private_rt_id)
        print(f"[+] Private route table created: {private_rt_id}")

        # Step 8 – Print Summary
        print("\n┌─────────────────────────────────────────┐")
        print("│        Infrastructure Created ✓         │")
        print("├─────────────────────────────────────────┤")
        for key, value in resources.items():
            print(f"│ {key:<15} {value:<23} │")
        print("└─────────────────────────────────────────┘")


    except ClientError as e:
        print(f"[ERROR] AWS API Error: {e.response['Error']['Code']} - {e.response['Error']['Message']}", file=sys.stderr)
        if vpc_id:
             print("\n[*] An error occurred. For a partial cleanup, run:")
             print(f"python {sys.argv[0]} destroy --vpc-name {args.vpc_name} --region {args.region}")
        sys.exit(1)


def destroy_infrastructure(args):
    """Tears down the AWS infrastructure based on VPC name."""
    ec2 = get_ec2_client(args.region)

    try:
        vpcs = ec2.describe_vpcs(Filters=[{"Name": "tag:Name", "Values": [args.vpc_name]}])
        if not vpcs["Vpcs"]:
            print(f"[ERROR] VPC with name '{args.vpc_name}' not found.", file=sys.stderr)
            sys.exit(1)

        vpc_id = vpcs["Vpcs"][0]["VpcId"]
        print(f"[*] Found VPC: {vpc_id} — starting teardown...")

        # Step 1 – Delete Route Tables
        route_tables = ec2.describe_route_tables(Filters=[{"Name": "vpc-id", "Values": [vpc_id]}])["RouteTables"]
        for rt in route_tables:
            rt_id = rt["RouteTableId"]
            is_main = any(assoc.get("Main") for assoc in rt.get("Associations", []))
            if is_main:
                continue
            for assoc in rt["Associations"]:
                try:
                    ec2.disassociate_route_table(AssociationId=assoc["RouteTableAssociationId"])
                except ClientError as e:
                    print(f"[WARNING] Could not disassociate RT {rt_id}: {e}", file=sys.stderr)
            try:
                ec2.delete_route_table(RouteTableId=rt_id)
                print(f"[-] Deleted route table: {rt_id}")
            except ClientError as e:
                print(f"[WARNING] Could not delete RT {rt_id}: {e}", file=sys.stderr)


        # Step 2 – Delete Subnets
        subnets = ec2.describe_subnets(Filters=[{"Name": "vpc-id", "Values": [vpc_id]}])["Subnets"]
        for subnet in subnets:
            subnet_id = subnet["SubnetId"]
            try:
                ec2.delete_subnet(SubnetId=subnet_id)
                print(f"[-] Deleted subnet: {subnet_id}")
            except ClientError as e:
                 print(f"[WARNING] Could not delete Subnet {subnet_id}: {e}", file=sys.stderr)

        # Step 3 – Detach and Delete Internet Gateway
        igws = ec2.describe_internet_gateways(Filters=[{"Name": "attachment.vpc-id", "Values": [vpc_id]}])["InternetGateways"]
        for igw in igws:
            igw_id = igw["InternetGatewayId"]
            try:
                ec2.detach_internet_gateway(InternetGatewayId=igw_id, VpcId=vpc_id)
                ec2.delete_internet_gateway(InternetGatewayId=igw_id)
                print(f"[-] Detached and deleted IGW: {igw_id}")
            except ClientError as e:
                print(f"[WARNING] Could not delete IGW {igw_id}: {e}", file=sys.stderr)

        # Step 4 – Delete VPC
        try:
            ec2.delete_vpc(VpcId=vpc_id)
            print(f"[-] VPC deleted: {vpc_id}")
        except ClientError as e:
            print(f"[FATAL] Could not delete VPC {vpc_id}: {e}", file=sys.stderr)
            sys.exit(1)

        print("[✓] All infrastructure destroyed successfully.")

    except ClientError as e:
        print(f"[ERROR] AWS API Error: {e.response['Error']['Code']} - {e.response['Error']['Message']}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    load_dotenv()
    parser = argparse.ArgumentParser(description="AWS VPC Infrastructure Automation CLI")
    subparsers = parser.add_subparsers(dest="action", help="Available actions")
    subparsers.required = True

    # Create command
    create_parser = subparsers.add_parser("create", help="Create the VPC infrastructure")
    create_parser.add_argument("--vpc-name", required=True, help="Name tag for the VPC and all related resources")
    create_parser.add_argument("--vpc-cidr", required=True, help="CIDR block for the VPC, e.g. 10.0.0.0/16")
    create_parser.add_argument("--public-cidr", required=True, help="CIDR block for the public subnet, e.g. 10.0.1.0/24")
    create_parser.add_argument("--private-cidr", required=True, help="CIDR block for the private subnet, e.g. 10.0.2.0/24")
    create_parser.add_argument("--region", help="AWS region (overrides .env)")
    create_parser.set_defaults(func=create_infrastructure)

    # Destroy command
    destroy_parser = subparsers.add_parser("destroy", help="Destroy the VPC infrastructure")
    destroy_parser.add_argument("--vpc-name", required=True, help="The Name tag of the VPC to find and destroy")
    destroy_parser.add_argument("--region", help="AWS region (overrides .env)")
    destroy_parser.set_defaults(func=destroy_infrastructure)

    args = parser.parse_args()
    args.func(args)
