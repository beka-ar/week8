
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
    region_name = region or os.getenv("AWS_DEFAULT_REGION")
    if not region_name:
        print("[ERROR] AWS region not specified. Set it via --region or in the .env file.", file=sys.stderr)
        sys.exit(1)
    return boto3.client("ec2", region_name=region_name)

def create_infrastructure(args):
    """Creates the AWS infrastructure based on provided arguments."""
    if not 1 <= args.num_subnets <= 200:
        print(f"[ERROR] Invalid number of subnets: {args.num_subnets}. Must be between 1 and 200.", file=sys.stderr)
        sys.exit(1)

    vpc_net = None
    try:
        if not validate_cidr(args.vpc_cidr):
            raise ValueError(f"Invalid VPC CIDR: {args.vpc_cidr}")
        vpc_net = ipaddress.IPv4Network(args.vpc_cidr)
    except ValueError as e:
        print(f"[ERROR] CIDR Validation Failed: {e}", file=sys.stderr)
        sys.exit(1)

    ec2 = get_ec2_client(args.region)
    resources = {}
    vpc_id = None

    try:
        print(f"[*] Creating VPC {args.vpc_name} in {ec2.meta.region_name}...")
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
        time.sleep(2)

        igw_response = ec2.create_internet_gateway(
            TagSpecifications=tag_spec("internet-gateway", f"{args.vpc_name}-igw")
        )
        igw_id = igw_response["InternetGateway"]["InternetGatewayId"]
        resources["IGW"] = igw_id
        ec2.attach_internet_gateway(InternetGatewayId=igw_id, VpcId=vpc_id)
        print(f"[+] IGW created and attached: {igw_id}")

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
        print(f"[+] Public route table created: {public_rt_id}")

        # Dynamically calculate subnet CIDRs
        subnet_bits = vpc_net.max_prefixlen - vpc_net.prefixlen
        new_prefix = vpc_net.prefixlen + (subnet_bits // 2 if subnet_bits > 1 else 1)

        all_subnets = list(vpc_net.subnets(new_prefix=new_prefix))
        if len(all_subnets) < args.num_subnets * 2:
            print(f"[ERROR] Not enough IP space in {args.vpc_cidr} for {args.num_subnets * 2} subnets.", file=sys.stderr)
            sys.exit(1)

        # Create Public Subnets
        for i in range(args.num_subnets):
            subnet_cidr = all_subnets[i].with_prefixlen
            subnet_name = f"{args.vpc_name}-public-subnet-{i+1}"
            print(f"[*] Creating public subnet {subnet_name} with CIDR {subnet_cidr}")
            subnet_response = ec2.create_subnet(
                VpcId=vpc_id,
                CidrBlock=subnet_cidr,
                TagSpecifications=tag_spec("subnet", subnet_name)
            )
            subnet_id = subnet_response["Subnet"]["SubnetId"]
            resources[f"PublicSubnet-{i+1}"] = subnet_id
            ec2.associate_route_table(SubnetId=subnet_id, RouteTableId=public_rt_id)

        # Create NAT Gateway and Private Subnets
        nat_gw_id = None
        if args.num_subnets > 0:
            # For simplicity, NAT GW is placed in the *first* public subnet
            print("[*] Allocating Elastic IP for NAT Gateway...")
            eip_response = ec2.allocate_address(Domain='vpc', TagSpecifications=tag_spec("elastic-ip", f"{args.vpc_name}-nat-eip"))
            eip_alloc_id = eip_response['AllocationId']
            resources['NAT EIP'] = eip_alloc_id

            print("[*] Creating NAT Gateway...")
            nat_gw_response = ec2.create_nat_gateway(
                SubnetId=resources["PublicSubnet-1"], # Place in the first public subnet
                AllocationId=eip_alloc_id,
                TagSpecifications=tag_spec("natgateway", f"{args.vpc_name}-nat-gw")
            )
            nat_gw_id = nat_gw_response['NatGateway']['NatGatewayId']
            resources['NAT GW'] = nat_gw_id
            print(f"[+] NAT Gateway created: {nat_gw_id}")
            waiter = ec2.get_waiter('nat_gateway_available')
            waiter.wait(NatGatewayIds=[nat_gw_id])
            time.sleep(5)

        private_rt_response = ec2.create_route_table(
            VpcId=vpc_id,
            TagSpecifications=tag_spec("route-table", f"{args.vpc_name}-private-rt")
        )
        private_rt_id = private_rt_response["RouteTable"]["RouteTableId"]
        resources["Private RT"] = private_rt_id
        if nat_gw_id:
            ec2.create_route(
                RouteTableId=private_rt_id,
                DestinationCidrBlock='0.0.0.0/0',
                NatGatewayId=nat_gw_id
            )
        print(f"[+] Private route table created: {private_rt_id}")

        for i in range(args.num_subnets):
            subnet_cidr = all_subnets[i + args.num_subnets].with_prefixlen
            subnet_name = f"{args.vpc_name}-private-subnet-{i+1}"
            print(f"[*] Creating private subnet {subnet_name} with CIDR {subnet_cidr}")
            subnet_response = ec2.create_subnet(
                VpcId=vpc_id,
                CidrBlock=subnet_cidr,
                TagSpecifications=tag_spec("subnet", subnet_name)
            )
            subnet_id = subnet_response["Subnet"]["SubnetId"]
            resources[f"PrivateSubnet-{i+1}"] = subnet_id
            ec2.associate_route_table(SubnetId=subnet_id, RouteTableId=private_rt_id)

        print("\n┌─────────────────────────────────────────┐")
        print("│        Infrastructure Created ✓         │")
        print("├─────────────────────────────────────────┤")
        for key, value in resources.items():
            print(f"│ {key:<18} {value:<20} │")
        print("└─────────────────────────────────────────┘")

    except ClientError as e:
        print(f"[ERROR] AWS API Error: {e.response['Error']['Code']} - {e.response['Error']['Message']}", file=sys.stderr)
        if vpc_id:
             print("\n[*] An error occurred. For a partial cleanup, run:")
             print(f"python {sys.argv[0]} destroy --vpc-name {args.vpc_name} --region {args.region or ''}")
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

        # Terminate instances, delete NAT gateways, etc. (More robust teardown)
        nat_gws = ec2.describe_nat_gateways(Filters=[{'Name': 'vpc-id', 'Values': [vpc_id]}])['NatGateways']
        for ngw in nat_gws:
            ngw_id = ngw['NatGatewayId']
            try:
                ec2.delete_nat_gateway(NatGatewayId=ngw_id)
                print(f"[-] Deleting NAT Gateway {ngw_id}...")
                waiter = ec2.get_waiter('nat_gateway_deleted')
                waiter.wait(NatGatewayIds=[ngw_id])
                print(f"[✓] NAT Gateway {ngw_id} deleted.")
            except ClientError as e:
                print(f"[WARNING] Could not delete NAT GW {ngw_id}: {e}", file=sys.stderr)
        # It takes a moment for the EIP to be disassociated.
        if nat_gws:
             time.sleep(30)

        eips = ec2.describe_addresses(Filters=[
            {'Name': 'tag:Name', 'Values': [f"{args.vpc_name}-nat-eip"]}
        ])['Addresses']
        for eip in eips:
            try:
                ec2.release_address(AllocationId=eip['AllocationId'])
                print(f"[-] Released Elastic IP: {eip['AllocationId']}")
            except ClientError as e:
                 print(f"[WARNING] Could not release EIP {eip['AllocationId']}: {e}", file=sys.stderr)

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

        subnets = ec2.describe_subnets(Filters=[{"Name": "vpc-id", "Values": [vpc_id]}])["Subnets"]
        for subnet in subnets:
            subnet_id = subnet["SubnetId"]
            try:
                ec2.delete_subnet(SubnetId=subnet_id)
                print(f"[-] Deleted subnet: {subnet_id}")
            except ClientError as e:
                 print(f"[WARNING] Could not delete Subnet {subnet_id}: {e}", file=sys.stderr)

        igws = ec2.describe_internet_gateways(Filters=[{"Name": "attachment.vpc-id", "Values": [vpc_id]}])["InternetGateways"]
        for igw in igws:
            igw_id = igw["InternetGatewayId"]
            try:
                ec2.detach_internet_gateway(InternetGatewayId=igw_id, VpcId=vpc_id)
                ec2.delete_internet_gateway(InternetGatewayId=igw_id)
                print(f"[-] Detached and deleted IGW: {igw_id}")
            except ClientError as e:
                print(f"[WARNING] Could not delete IGW {igw_id}: {e}", file=sys.stderr)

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
    create_parser.add_argument("--vpc-cidr", default="10.0.0.0/16", help="CIDR block for the VPC (default: 10.0.0.0/16)")
    create_parser.add_argument("--num-subnets", type=int, default=1, help="Number of public and private subnets to create (1-200)")
    create_parser.add_argument("--region", help="AWS region (overrides .env)")
    create_parser.set_defaults(func=create_infrastructure)

    # Destroy command
    destroy_parser = subparsers.add_parser("destroy", help="Destroy the VPC infrastructure")
    destroy_parser.add_argument("--vpc-name", required=True, help="The Name tag of the VPC to find and destroy")
    destroy_parser.add_argument("--region", help="AWS region (overrides .env)")
    destroy_parser.set_defaults(func=destroy_infrastructure)

    args = parser.parse_args()
    args.func(args)
