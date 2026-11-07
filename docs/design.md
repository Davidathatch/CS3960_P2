P2A: Infrastructure Design
Carter Ma, David Thatcher, Ethan Krantz, & Olivia Matvejeva

Overview
Our plan is to use the URL shortener from P1 (https://github.com/rstutsman/url-shortener/tree/p1) and scale that to a real multi-instance service. In P1, each instance only kept its own links and click counts in Python dictionaries and its own memory, so a link in one instance couldn’t be found on another, and a new instance had no links. For P2, we’ll move link mappings and click counts into a shared DynamoDB table and have several copies of the app running behind an internal ALB and ASG. The main app change is replacing the dictionaries with DynamoDB calls, which keeps development small. That way, any instance can create and resolve links, and instances can be added/removed without losing any data. During scaling and replacement, links created through one instance must resolve through any other, and links and click counts must survive an instance being replaced.
What interests us is how the shared database will behave under realistic traffic, especially when a few popular links get most of the requests compared with traffic spread evenly across many links. Redirects look read-heavy, but every redirect also updates that link’s click count, so each redirect is a read+write. Since writes cost more than reads, we want to see how DynamoDB handles this, and want to test whether caching popular links on each instance could reduce latency and DynamoDB reads even though the writes still happen.
One concern we have is duplicate short codes. While P1 checked for duplicates with a lock that works inside one process, two instances could still potentially create the same code. We plan to use a DynamoDB conditional write so that the second one would fail and try again with a new code.
Infrastructure
Overview: Benchmark requests start at our Locust load generator, which runs in an EC2 instance within our VPC. Locust sends HTTP requests to an internal ALB, which forwards each request to one of the link shortener instances in an ASG. Link shorteners read/write link mappings via DynamoDB.

Deployment: We will use CloudFormation to manage the deployment of two stacks: one will be persistent, the other will only be initiated during development and testing. The persistent stack will include security groups and our DynamoDB configuration. Because these cost little to nothing while idle, we won’t terminate them between uses. The non-persistent stack will include the ALB, ASG, link shortener instance template, and Locust instance. Along with these templates, we will create startup and shutdown scripts to ensure all relevant resource management operations are executed by team members.

Testing: We will monitor performance using CloudWatch, ALB metrics (request count, latency, 5xx errors, etc.), EC2 CPU usage, DynamoDB capacity consumption, and Locust’s reports.

Limiting Outside Access: Nobody on the internet will be able to access these resources. The ALB will use an internal scheme and have no public address. Only the Locust instance will be able to send requests since it’s in the same VPC. Link shortener instances will reach DynamoDB via a DynamoDB gateway. Team members will reach instances via SSM, so assigning public IP addresses and opening ports to internet traffic won’t be necessary. Additionally, security groups will be configured so the Locust instance doesn’t accept inbound traffic, the ALB security group only accepts HTTP traffic from the Locust security group, and the link shortener instances only accept traffic on the server’s port and from the ALB security group.


Component
Service / Tool
Size
Start
Max Tested
Load Generator
Locust on EC2
t4g.medium
1
1 (2 if Locust becomes the bottleneck)
Load Balancer
ALB
Managed
1
1
Server Instances
EC2 in an ASG
t4g.small
2
4
Shared State
DynamoDB
One table
1
1
Monitoring
CloudWatch + Locust output
N/A
N/A
N/A



Core Question
The question we want to answer in our project is “Does a per-instance cache reduce latency and DynamoDB reads, and how does that depend on whether traffic is concentrated on a few popular links or spread across many links?” To answer this question, we plan to compare the app with and without a small in-memory cache on each instance. With the cache, each instance will check its memory for a code before reading from DynamoDB, and entries will expire after about 60 seconds. We’ll run each version under two traffic patterns: even traffic across all links, and uneven traffic where a few links are much more popular and receive most of the redirects.

We expect that the cache will cut the DynamoDB reads by a significant amount when the traffic is uneven and concentrated on a few popular links, since those will likely stay in each instance’s cache. However, when the traffic is spread evenly, we expect the benefit to be much smaller since lookups will much more often not be cached and require reads from DynamoDB. Even with the more popular links, we predict that latency will reduce by some amount, but nothing considerable, since every redirect still writes its click count to DynamoDB. Since short links don’t change, we shouldn’t have too much trouble with the cache going stale.


To create a workload, we will use Locust running in our VPC, with redirects not followed so that nothing can go to external websites. Before each run, we will create a certain amount of links (ex: 1000). For even traffic, Locust “users” will click links evenly across all 1000; for uneven traffic, about 90% of redirects will go to about 10 links. That gives four runs (with and without the cache, under each traffic pattern), each lasting about 5–10 minutes. Each run will be mostly redirects and only a small number of link creations. Every run uses the same mix of redirects and link creations, the same number of Locust users, and the same number of app instances (ex: 2), so the only differences between runs are whether the cache is on and which traffic pattern is used.

To judge the results, we’ll use Locust’s reports for throughput (requests per second), p50 and p99 latency, and failures. From CloudWatch, we’ll track DynamoDB read and write units consumed, ALB response time and 5xx errors, and EC2 CPU usage. We’ll also have the app track cache hits and misses as a summary count rather than logging every request, to keep CloudWatch costs down.


Cost
AWS Pricing Calculator Estimate: https://calculator.aws/#/estimate?id=324c1bf79401c72d27b9af772f5c87d7147b2bdb

Our AWS Pricing Calculator estimate uses US West (Oregon). For a two-hour work session, we plan to use two t4g.small app instances, one t4g.medium Locust instance, an internal ALB, and an on-demand DynamoDB table. Each EC2 instance has an 8 GB gp3 volume. We estimate about $0.48 per session: $0.15 for EC2 and storage, $0.05 for the ALB, $0.18 for DynamoDB requests, $0.08 for private SSM endpoints, and $0.02 for local networking. Default CloudWatch metrics and Locust reports should add no monitoring charge because we won’t log every request.

Our limit is four runs of at most 10 minutes and 100 requests per second total, even if we add a second Locust instance. We’ll create up to 1,000 links before each run. Budgeting for a read and a click-count write on every redirect gives us up to 240,000 reads and 244,000 writes; caching should reduce the reads. We’ll keep the ASG at no more than four app instances and use at most two Locust instances. Locust’s run-time setting will stop each run automatically.

The calculator displays $18.53/month for the ALB because it assumes the ALB runs all month; its estimated two-hour cost is about $0.05. Our session total also includes the SSM endpoints separately from the linked estimate. After each session, we’ll delete the temporary stack, including the ALB, EC2 instances, volumes, and SSM endpoints. We’ll keep the DynamoDB table, gateway endpoints, and security groups; the small table should cost less than $0.01 per month between sessions. Accidentally leaving the temporary stack up without traffic would cost about $1 overnight, $3–4 for a day, or roughly $100 for a month.

Permissions and Hardening
Our team needs permission to create, change, and delete everything in our two stacks: EC2 instances and launch templates, the ALB and ASG, security groups, the DynamoDB table, VPC endpoints, and the IAM roles for our instances. The running link shortener instances need much less. They can only read, create, and update records in our one DynamoDB table, and they connect through SSM so we don’t need SSH. The Locust instance gets its own role with SSM access only, since it just sends HTTP requests to the ALB. Only the Locust instance can reach the ALB, and nothing is reachable from the internet. Launch templates will require IMDSv2 so a bug in the app can’t be used to steal instance credentials, and EBS volumes will be encrypted. Because the app redirects to saved URLs, link creation will accept only http and https URLs, which blocks schemes like javascript:. Traffic between Locust and the ALB uses plain HTTP inside the private VPC, a tradeoff we accept since nothing is publicly reachable. We’d like staff to confirm that our accounts can create IAM roles through CloudFormation, and flag any quotas we might hit.

We’d like staff to confirm that we can create the private SSM endpoints needed for instances without public IPs. David worked on infrastructure, Olivia on security, Ethan on the experiment, and Carter on costs. AI was used to check costs and security assumptions.
