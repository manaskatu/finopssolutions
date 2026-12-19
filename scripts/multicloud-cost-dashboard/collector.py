"""
AWS Cost Data Collector
Collects data from: Cost Explorer, Cost Anomaly Detection,
Cost Optimization Hub, Compute Optimizer, Budgets, and CloudTrail.
"""
import boto3
from datetime import datetime, timedelta
import calendar
import json
import re
from datetime import timezone


# Lookback window for cost anomaly detection. Widened from the old 30 days to 90
# so lower-impact anomalies (e.g. Secrets Manager / VPC) that fall outside a
# one-month window are still surfaced. Single source of truth for the window.
ANOMALY_LOOKBACK_DAYS = 90


# --- Tech Debt & Licensing thresholds (single source of truth) ---------------
# All tech-debt signals are derived from LIVE API responses; these constants
# only classify what "debt" means. No resource counts or dollar amounts are
# hardcoded anywhere below.

# EC2 instance-type family prefixes considered previous-generation (tech debt).
# Current-gen families (e.g. t3, m5, c5, r5, m6, c6, r6) are intentionally NOT
# listed so they are classified as not-debt.
PREVIOUS_GEN_EC2_FAMILIES = {'t2', 'm4', 'c4', 'm3', 'c3', 'r3', 'i2'}

# Lambda runtimes still maintained by AWS. Any runtime NOT in this set is
# flagged as deprecated/approaching end-of-support.
SUPPORTED_LAMBDA_RUNTIMES = {
    'python3.10', 'python3.11', 'python3.12', 'python3.13',
    'nodejs18.x', 'nodejs20.x', 'nodejs22.x',
    'java11', 'java17', 'java21',
    'dotnet6', 'dotnet8',
    'ruby3.2', 'ruby3.3',
    'go1.x', 'provided.al2', 'provided.al2023',
}

# EBS snapshots older than this many days are considered stale.
STALE_SNAPSHOT_DAYS = 90

# IAM access keys older than this many days are considered stale.
STALE_ACCESS_KEY_DAYS = 90

# Latest generally-available EKS control-plane version. Clusters behind this
# are flagged as needing an upgrade.
LATEST_EKS_VERSION = '1.31'

# Minimum "current" major version per RDS engine. Instances on a major below
# the mapped value are flagged as running an old engine major.
OLD_RDS_ENGINE_MAJORS = {
    'mysql': 8,
    'mariadb': 10,
    'postgres': 14,
    'aurora-mysql': 8,
    'aurora-postgresql': 14,
    'oracle-ee': 19,
    'oracle-se2': 19,
    'sqlserver-ex': 15,
    'sqlserver-web': 15,
    'sqlserver-se': 15,
    'sqlserver-ee': 15,
}


# --- AI Unit Economics (FinOpsForAI) constants --------------------------------
# Real data only: CloudWatch AWS/Bedrock + Cost Explorer gross Usage cost.
UE_WINDOW_DAYS = 30
UE_BEDROCK_NAMESPACE = 'AWS/Bedrock'
UE_MODEL_DIMENSION = 'ModelId'
UE_METRIC_INVOCATIONS = 'Invocations'
UE_METRIC_INPUT_TOKENS = 'InputTokenCount'
UE_METRIC_OUTPUT_TOKENS = 'OutputTokenCount'
UE_METRIC_LATENCY = 'InvocationLatency'
UE_METRIC_TTFT = 'TimeToFirstToken'
UE_BEDROCK_SERVICE = 'Amazon Bedrock'
UE_AGENTCORE_SERVICE = 'Amazon Bedrock AgentCore'
UE_SAGEMAKER_NAMESPACE = '/aws/sagemaker/Endpoints'
UE_GPU_METRIC = 'GPUUtilization'
UE_NO_DATA = 'Currently No Data is Available'
UE_CW_PERIOD_SECONDS = 86400
UE_TOKENS_PER_1K = 1000
UE_TOKENS_PER_1M = 1000000


class CostCollector:
    # Map region codes to Cost Explorer region display names
    REGION_MAP = {
        'us-east-1': 'us-east-1',
        'us-east-2': 'us-east-2',
        'us-west-1': 'us-west-1',
        'us-west-2': 'us-west-2',
        'eu-west-1': 'eu-west-1',
        'eu-west-2': 'eu-west-2',
        'eu-central-1': 'eu-central-1',
        'ap-southeast-1': 'ap-southeast-1',
        'ap-southeast-2': 'ap-southeast-2',
        'ap-northeast-1': 'ap-northeast-1',
        'ca-central-1': 'ca-central-1',
        'sa-east-1': 'sa-east-1',
    }

    def __init__(self):
        pass

    def _get_region_filter(self):
        """Build a filter for the selected region plus global services."""
        # Include the region plus global/untagged region services
        return {
            'Dimensions': {'Key': 'REGION', 'Values': [self.region, 'global']}
        }

    def _usage_filter(self):
        """Filter for GROSS usage cost (before credits/refunds are applied).

        The account's net UnblendedCost is ~$0 because AWS credits offset all
        usage. Filtering to RECORD_TYPE=Usage yields the real consumption cost
        the credits are paying for. Used account-wide (no region filter) on the
        overview cost methods.
        """
        return {'Dimensions': {'Key': 'RECORD_TYPE', 'Values': ['Usage']}}

    def collect_all(self, region='us-east-1'):
        """Collect all cost data."""
        self.region = region
        self.ce = boto3.client('ce', region_name='us-east-1')  # CE is global, always us-east-1
        self.co = boto3.client('compute-optimizer', region_name=region)
        self.budgets = boto3.client('budgets', region_name=region)
        self.sts = boto3.client('sts', region_name=region)

        account_id = self.sts.get_caller_identity()['Account']
        now = datetime.utcnow()

        data = {
            "collected_at": now.isoformat() + "Z",
            "region": region,
            "current_month": self._get_current_month_cost(now),
            "last_month": self._get_last_month_cost(now),
            "cost_by_service": self._get_cost_by_service(now),
            "daily_costs": self._get_daily_costs(now),
            "forecast": self._get_forecast(now),
            "anomalies": self._get_anomalies(),
            "optimization": self._get_optimization_recommendations(),
            "budgets": self._get_budgets(account_id),
            "savings_plans": self._get_savings_plans(now),
            "tags_coverage": self._get_tags_coverage(now),
            "untagged_resources": self._get_untagged_resources(),
            "ai_ml_costs": self._get_ai_ml_costs(now),
        }

        # If current month has no services or very few, use last month data
        if len(data["cost_by_service"]) < 2:
            data["cost_by_service"] = self._get_cost_by_service_last_month(now)

        # ADDITIVE: tech-debt & licensing snapshot. Placed last so no existing
        # key order/shape changes. Orchestrator is never-throw.
        data["tech_debt"] = self._get_tech_debt(now)

        # ADDITIVE: AI Unit Economics (never-throw orchestrator).
        data["ai_unit_economics"] = self._get_ai_unit_economics(now)

        # ADDITIVE: AI Anomalies Detection (never-throw).
        try:
            data["ai_anomalies"] = self._get_ai_anomalies(now, data["ai_unit_economics"])
        except Exception as e:
            data["ai_anomalies"] = {"has_data": False, "errors": ['orchestrator: %s' % e]}

        # ADDITIVE: Governance tab card sections (never-throw).
        try:
            data["governance_details"] = self._get_governance_details(now, data)
        except Exception as e:
            data["governance_details"] = {"errors": ['orchestrator: %s' % e]}

        # ADDITIVE: Model routing (LLM Model Impact Analyzer) and RAG Optimisation
        # (FinOpsForAI). Live data only; never-throw so no other key is affected.
        try:
            data["ai_model_routing"] = self._get_ai_model_routing(now, data["ai_unit_economics"])
        except Exception as e:
            data["ai_model_routing"] = {"has_data": False, "errors": ['orchestrator: %s' % e]}
        try:
            data["ai_rag"] = self._get_ai_rag(now, data["ai_unit_economics"])
        except Exception as e:
            data["ai_rag"] = {"has_data": False, "errors": ['orchestrator: %s' % e]}

        # ADDITIVE: live data for the Resource Optimization tab (never-throw; an
        # import or collection failure here cannot affect any other snapshot key).
        try:
            from resource_optimization import collect_aws
            data["resource_optimization"] = collect_aws(region)
        except Exception as e:
            data["resource_optimization"] = {"provider": "aws", "region": region,
                                             "error": str(e), "sections": []}

        # ADDITIVE: Carbon and energy optimization tab, populated by the
        # 'Carbon Emissions' AgentCore agent (never-throw).
        try:
            from carbon_engine import collect as collect_carbon
            data["carbon_energy"] = collect_carbon(region)
        except Exception as e:
            data["carbon_energy"] = {"provider": "aws", "region": region,
                                     "status": "error", "message": str(e)}

        return data

    def _get_current_month_cost(self, now):
        """Get current month-to-date GROSS usage cost plus credits applied.

        Account-wide (no region filter). One CE call grouped by RECORD_TYPE so
        the gross Usage total and the Credit amount come from the same window.
        Returns the gross usage as ``total`` so the MTD KPI shows real spend,
        plus ``credits_applied`` (AWS native sign, negative) and ``net``.
        """
        try:
            start = now.replace(day=1).strftime('%Y-%m-%d')
            end = now.strftime('%Y-%m-%d')
            if start == end:
                end = (now + timedelta(days=1)).strftime('%Y-%m-%d')
            r = self.ce.get_cost_and_usage(
                TimePeriod={'Start': start, 'End': end},
                Granularity='MONTHLY',
                Metrics=['UnblendedCost'],
                GroupBy=[{'Type': 'DIMENSION', 'Key': 'RECORD_TYPE'}]
            )
            usage = 0.0
            credit = 0.0
            for result in r.get('ResultsByTime', []):
                for group in result.get('Groups', []):
                    record_type = group['Keys'][0]
                    amount = float(group['Metrics']['UnblendedCost']['Amount'])
                    if record_type == 'Usage':
                        usage += amount
                    elif record_type == 'Credit':
                        credit += amount
            return {
                "total": round(usage, 2),
                "credits_applied": round(credit, 2),
                "net": round(usage + credit, 2),
                "start": start,
                "end": end,
            }
        except Exception as e:
            return {"total": 0, "error": str(e)}

    def _get_last_month_cost(self, now):
        """Get last full month GROSS usage cost (account-wide, consistent metric)."""
        try:
            first_of_month = now.replace(day=1)
            end = first_of_month.strftime('%Y-%m-%d')
            start = (first_of_month - timedelta(days=1)).replace(day=1).strftime('%Y-%m-%d')
            r = self.ce.get_cost_and_usage(
                TimePeriod={'Start': start, 'End': end},
                Granularity='MONTHLY',
                Metrics=['UnblendedCost'],
                Filter=self._usage_filter()
            )
            total = float(r['ResultsByTime'][0]['Total']['UnblendedCost']['Amount'])
            return {"total": round(total, 2), "start": start, "end": end}
        except Exception as e:
            return {"total": 0, "error": str(e)}

    def _get_cost_by_service(self, now):
        """Get GROSS usage cost breakdown by service for current month (account-wide)."""
        try:
            start = now.replace(day=1).strftime('%Y-%m-%d')
            end = now.strftime('%Y-%m-%d')
            if start == end:
                end = (now + timedelta(days=1)).strftime('%Y-%m-%d')
            r = self.ce.get_cost_and_usage(
                TimePeriod={'Start': start, 'End': end},
                Granularity='MONTHLY',
                Metrics=['UnblendedCost'],
                GroupBy=[{'Type': 'DIMENSION', 'Key': 'SERVICE'}],
                Filter=self._usage_filter()
            )
            services = []
            for result in r['ResultsByTime']:
                for group in result['Groups']:
                    cost = float(group['Metrics']['UnblendedCost']['Amount'])
                    if cost > 0.001:
                        services.append({
                            "service": group['Keys'][0],
                            "cost": round(cost, 2)
                        })
            services.sort(key=lambda x: x['cost'], reverse=True)
            return services
        except Exception as e:
            return []

    def _get_cost_by_service_last_month(self, now):
        """Get GROSS usage cost breakdown by service for LAST month (account-wide)."""
        try:
            first_of_month = now.replace(day=1)
            end = first_of_month.strftime('%Y-%m-%d')
            start = (first_of_month - timedelta(days=1)).replace(day=1).strftime('%Y-%m-%d')
            r = self.ce.get_cost_and_usage(
                TimePeriod={'Start': start, 'End': end},
                Granularity='MONTHLY',
                Metrics=['UnblendedCost'],
                GroupBy=[{'Type': 'DIMENSION', 'Key': 'SERVICE'}],
                Filter=self._usage_filter()
            )
            services = []
            for result in r['ResultsByTime']:
                for group in result['Groups']:
                    cost = float(group['Metrics']['UnblendedCost']['Amount'])
                    if cost > 0.001:
                        services.append({
                            "service": group['Keys'][0],
                            "cost": round(cost, 2)
                        })
            services.sort(key=lambda x: x['cost'], reverse=True)
            return services
        except Exception:
            return []

    def _get_daily_costs(self, now):
        """Get daily GROSS usage cost for last 14 days (account-wide)."""
        try:
            start = (now - timedelta(days=14)).strftime('%Y-%m-%d')
            end = now.strftime('%Y-%m-%d')
            r = self.ce.get_cost_and_usage(
                TimePeriod={'Start': start, 'End': end},
                Granularity='DAILY',
                Metrics=['UnblendedCost'],
                Filter=self._usage_filter()
            )
            days = []
            for result in r['ResultsByTime']:
                days.append({
                    "date": result['TimePeriod']['Start'],
                    "cost": round(float(result['Total']['UnblendedCost']['Amount']), 2)
                })
            return days
        except Exception as e:
            return []

    def _get_forecast(self, now):
        """Forecast remaining spend on the GROSS usage basis (account-wide).

        CE's get_cost_forecast on net UnblendedCost returns ~0 (credits), which
        is misleading next to the now-gross KPIs. Try the forecast with the
        usage filter; if CE rejects/zeroes it (short windows are common), fall
        back to a run-rate projection from gross MTD so the "Projected remaining
        spend" card stays truthful.
        """
        try:
            start = now.strftime('%Y-%m-%d')
            next_month = (now.replace(day=28) + timedelta(days=4)).replace(day=1)
            end = next_month.strftime('%Y-%m-%d')
            if start >= end:
                return {"total": 0, "note": "End of month"}
            try:
                r = self.ce.get_cost_forecast(
                    TimePeriod={'Start': start, 'End': end},
                    Granularity='MONTHLY',
                    Metric='UNBLENDED_COST',
                    Filter=self._usage_filter()
                )
                fc = round(float(r['Total']['Amount']), 2)
                if fc > 0:
                    return {"total": fc}
            except Exception:
                pass
            # Run-rate fallback from gross MTD.
            gross_mtd = self._get_current_month_cost(now).get("total", 0)
            days_in_month = calendar.monthrange(now.year, now.month)[1]
            if now.day > 0 and gross_mtd > 0:
                run_rate_total = gross_mtd / now.day * days_in_month
                remaining = max(run_rate_total - gross_mtd, 0)
                return {"total": round(remaining, 2), "note": "run-rate projection"}
            return {"total": 0, "note": "run-rate projection"}
        except Exception as e:
            return {"total": 0, "error": str(e)}

    def _get_anomalies(self):
        """Get recent cost anomalies."""
        try:
            r = self.ce.get_anomalies(
                DateInterval={
                    'StartDate': (datetime.utcnow() - timedelta(days=ANOMALY_LOOKBACK_DAYS)).strftime('%Y-%m-%d'),
                    'EndDate': datetime.utcnow().strftime('%Y-%m-%d')
                },
                MaxResults=20
            )
            anomalies = []
            for a in r.get('Anomalies', []):
                anomalies.append({
                    "id": a.get('AnomalyId', ''),
                    "start_date": a.get('AnomalyStartDate', ''),
                    "end_date": a.get('AnomalyEndDate', ''),
                    "score": a.get('AnomalyScore', {}).get('CurrentScore', 0),
                    "impact": a.get('Impact', {}).get('TotalImpact', 0),
                    "service": a.get('RootCauses', [{}])[0].get('Service', 'Unknown') if a.get('RootCauses') else 'Unknown',
                    "status": a.get('Feedback', 'NO_FEEDBACK'),
                })
            return {"count": len(anomalies), "items": anomalies}
        except Exception as e:
            return {"count": 0, "items": [], "error": str(e)}

    def _get_optimization_recommendations(self):
        """Get optimization recommendations from Compute Optimizer."""
        recommendations = []
        try:
            r = self.co.get_ec2_instance_recommendations(maxResults=20)
            for rec in r.get('instanceRecommendations', []):
                current = rec.get('currentInstanceType', '')
                finding = rec.get('finding', '')
                instance_id = rec.get('instanceArn', '').split('/')[-1]
                options = rec.get('recommendationOptions', [])
                suggested = options[0].get('instanceType', '') if options else ''
                estimated_savings = 0
                if options and options[0].get('estimatedMonthlySavings'):
                    estimated_savings = float(options[0]['estimatedMonthlySavings'].get('value', 0))
                recommendations.append({
                    "resource_id": instance_id,
                    "resource_type": "EC2",
                    "current": current,
                    "recommended": suggested,
                    "finding": finding,
                    "monthly_savings": round(estimated_savings, 2)
                })
        except Exception:
            pass

        try:
            r = self.co.get_ebs_volume_recommendations(maxResults=20)
            for rec in r.get('volumeRecommendations', []):
                vol_id = rec.get('volumeArn', '').split('/')[-1]
                finding = rec.get('finding', '')
                current_config = rec.get('currentConfiguration', {})
                current_type = current_config.get('volumeType', '')
                current_size = current_config.get('volumeSize', 0)
                recommendations.append({
                    "resource_id": vol_id,
                    "resource_type": "EBS",
                    "current": f"{current_type} ({current_size} GB)",
                    "recommended": "Review sizing",
                    "finding": finding,
                    "monthly_savings": 0
                })
        except Exception:
            pass

        try:
            r = self.co.get_lambda_function_recommendations(maxResults=20)
            for rec in r.get('lambdaFunctionRecommendations', []):
                fn_name = rec.get('functionArn', '').split(':')[-1]
                finding = rec.get('finding', '')
                current_mem = rec.get('currentMemorySize', 0)
                options = rec.get('memorySizeRecommendationOptions', [])
                recommended = "Review memory"
                monthly_savings = 0
                if options:
                    rec_mem = options[0].get('memorySize')
                    if rec_mem:
                        recommended = f"{rec_mem} MB memory"
                    savings = options[0].get('estimatedMonthlySavings')
                    if savings:
                        monthly_savings = round(float(savings.get('value', 0)), 2)
                recommendations.append({
                    "resource_id": fn_name,
                    "resource_type": "Lambda",
                    "current": f"{current_mem} MB memory",
                    "recommended": recommended,
                    "finding": finding,
                    "monthly_savings": monthly_savings
                })
        except Exception:
            pass

        try:
            r = self.co.get_auto_scaling_group_recommendations(maxResults=20)
            for rec in r.get('autoScalingGroupRecommendations', []):
                asg_name = rec.get('autoScalingGroupName', '') or rec.get('autoScalingGroupArn', '').split('/')[-1]
                finding = rec.get('finding', '')
                current = rec.get('currentConfiguration', {}).get('instanceType', '')
                options = rec.get('recommendationOptions', [])
                recommended = "Review sizing"
                monthly_savings = 0
                if options:
                    rec_type = options[0].get('configuration', {}).get('instanceType')
                    if rec_type:
                        recommended = rec_type
                    savings = options[0].get('estimatedMonthlySavings')
                    if savings:
                        monthly_savings = round(float(savings.get('value', 0)), 2)
                recommendations.append({
                    "resource_id": asg_name,
                    "resource_type": "AutoScalingGroup",
                    "current": current,
                    "recommended": recommended,
                    "finding": finding,
                    "monthly_savings": monthly_savings
                })
        except Exception:
            pass

        try:
            r = self.co.get_ecs_service_recommendations(maxResults=20)
            for rec in r.get('ecsServiceRecommendations', []):
                svc_id = rec.get('serviceArn', '').split('/')[-1]
                finding = rec.get('finding', '')
                current_config = rec.get('currentServiceConfiguration', {})
                current = f"{current_config.get('memory', 0)} MB / {current_config.get('cpu', 0)} CPU"
                options = rec.get('recommendationOptions', [])
                monthly_savings = 0
                if options:
                    savings = options[0].get('estimatedMonthlySavings')
                    if savings:
                        monthly_savings = round(float(savings.get('value', 0)), 2)
                recommendations.append({
                    "resource_id": svc_id,
                    "resource_type": "ECS",
                    "current": current,
                    "recommended": "Review task sizing",
                    "finding": finding,
                    "monthly_savings": monthly_savings
                })
        except Exception:
            pass

        return {"count": len(recommendations), "recommendations": recommendations}

    def _get_budgets(self, account_id):
        """Get AWS Budget information."""
        try:
            r = self.budgets.describe_budgets(AccountId=account_id)
            budgets = []
            for b in r.get('Budgets', []):
                limit = float(b.get('BudgetLimit', {}).get('Amount', 0))
                actual = float(b.get('CalculatedSpend', {}).get('ActualSpend', {}).get('Amount', 0))
                forecasted = float(b.get('CalculatedSpend', {}).get('ForecastedSpend', {}).get('Amount', 0))
                pct = round((actual / limit * 100), 1) if limit > 0 else 0
                budgets.append({
                    "name": b.get('BudgetName', ''),
                    "limit": limit,
                    "actual": round(actual, 2),
                    "forecasted": round(forecasted, 2),
                    "pct_used": pct,
                    "type": b.get('BudgetType', ''),
                })
            return {"count": len(budgets), "items": budgets}
        except Exception as e:
            return {"count": 0, "items": [], "error": str(e)}

    def _get_savings_plans(self, now):
        """Get Savings Plans coverage info."""
        try:
            start = (now - timedelta(days=30)).strftime('%Y-%m-%d')
            end = now.strftime('%Y-%m-%d')
            r = self.ce.get_savings_plans_coverage(
                TimePeriod={'Start': start, 'End': end},
                Granularity='MONTHLY'
            )
            coverage = r.get('SavingsPlansCoverages', [])
            if coverage:
                cov = coverage[0].get('Coverage', {})
                return {
                    "coverage_pct": round(float(cov.get('CoveragePercentage', '0')), 1),
                    "on_demand_cost": round(float(cov.get('OnDemandCost', '0')), 2),
                    "spend_covered": round(float(cov.get('SpendCoveredBySavingsPlans', '0')), 2),
                }
            return {"coverage_pct": 0}
        except Exception as e:
            return {"coverage_pct": 0, "error": str(e)}

    def _get_tags_coverage(self, now):
        """Get cost allocation tags coverage."""
        try:
            r = self.ce.list_cost_allocation_tags(Status='Active', MaxResults=50)
            active_tags = len(r.get('CostAllocationTags', []))
            return {"active_tags": active_tags}
        except Exception as e:
            return {"active_tags": 0, "error": str(e)}

    def _get_untagged_resources(self):
        """Get resources that have no tags or are missing required tags using Resource Groups Tagging API."""
        tagging = boto3.client('resourcegroupstaggingapi', region_name=self.region)
        required_tags = ['Name', 'Environment', 'Owner', 'Project', 'CostCenter']

        untagged_resources = []
        summary = {
            "total_resources": 0,
            "fully_untagged": 0,
            "missing_required_tags": 0,
            "by_service": {},
            "by_missing_tag": {tag: 0 for tag in required_tags},
        }

        try:
            paginator = tagging.get_paginator('get_resources')
            # Get all resources in the region
            for page in paginator.paginate(ResourcesPerPage=100):
                for resource in page.get('ResourceTagMappingList', []):
                    arn = resource.get('ResourceARN', '')
                    tags = {t['Key']: t['Value'] for t in resource.get('Tags', [])}
                    summary["total_resources"] += 1

                    # Determine the service from the ARN
                    service = self._extract_service_from_arn(arn)

                    # Track by service
                    if service not in summary["by_service"]:
                        summary["by_service"][service] = {"total": 0, "untagged": 0, "missing_required": 0}
                    summary["by_service"][service]["total"] += 1

                    # Check if fully untagged
                    if not tags:
                        summary["fully_untagged"] += 1
                        summary["by_service"][service]["untagged"] += 1
                        missing = required_tags[:]
                    else:
                        missing = [t for t in required_tags if t not in tags]

                    if missing:
                        summary["missing_required_tags"] += 1
                        summary["by_service"][service]["missing_required"] += 1
                        for tag in missing:
                            summary["by_missing_tag"][tag] += 1

                        # Store resource details (limit to 200 for performance)
                        if len(untagged_resources) < 200:
                            resource_id = self._extract_resource_id_from_arn(arn)
                            untagged_resources.append({
                                "arn": arn,
                                "resource_id": resource_id,
                                "service": service,
                                "existing_tags": tags,
                                "missing_tags": missing,
                                "fully_untagged": len(tags) == 0,
                            })
        except Exception as e:
            return {
                "summary": summary,
                "resources": untagged_resources,
                "error": str(e)
            }

        return {
            "summary": summary,
            "resources": untagged_resources,
        }

    def _extract_service_from_arn(self, arn):
        """Extract service name from an ARN."""
        # arn:aws:service:region:account:resource
        parts = arn.split(':')
        if len(parts) >= 3:
            service = parts[2]
            service_map = {
                'ec2': 'EC2',
                's3': 'S3',
                'rds': 'RDS',
                'lambda': 'Lambda',
                'elasticloadbalancing': 'ELB',
                'dynamodb': 'DynamoDB',
                'sqs': 'SQS',
                'sns': 'SNS',
                'kms': 'KMS',
                'secretsmanager': 'Secrets Manager',
                'iam': 'IAM',
                'logs': 'CloudWatch Logs',
                'cloudwatch': 'CloudWatch',
                'elasticache': 'ElastiCache',
                'ecs': 'ECS',
                'eks': 'EKS',
                'ssm': 'SSM',
                'cloudformation': 'CloudFormation',
                'route53': 'Route53',
            }
            return service_map.get(service, service)
        return 'Unknown'

    def _extract_resource_id_from_arn(self, arn):
        """Extract a human-readable resource ID from an ARN."""
        parts = arn.split(':')
        if len(parts) >= 6:
            resource_part = ':'.join(parts[5:])
            # Handle formats like type/id or just id
            if '/' in resource_part:
                return resource_part.split('/')[-1]
            return resource_part
        return arn

    # AI/ML Services tracked by FinOps for AI
    AI_ML_SERVICES = [
        'Amazon SageMaker',
        'Amazon Bedrock',
        'Amazon Rekognition',
        'Amazon Comprehend',
        'Amazon Textract',
        'Amazon Polly',
        'Amazon Translate',
        'Amazon Transcribe',
        'Amazon Lex',
        'Amazon Personalize',
        'Amazon Forecast',
        'Amazon Kendra',
        'Amazon CodeWhisperer',
        'Amazon Q',
    ]

    def _get_ai_ml_costs(self, now):
        """Collect AI/ML service costs, SageMaker inventory, and Bedrock usage."""
        result = {
            "services": self._get_ai_service_costs(now),
            "monthly_trend": self._get_ai_monthly_trend(now),
            "sagemaker": self._get_sagemaker_inventory(),
            "bedrock": self._get_bedrock_info(),
            "forecast": self._get_ai_forecast(now),
            "total_current_month": 0,
            "total_last_month": 0,
        }

        # Calculate totals
        for svc in result["services"]:
            result["total_current_month"] += svc.get("current_month", 0)
            result["total_last_month"] += svc.get("last_month", 0)

        result["total_current_month"] = round(result["total_current_month"], 2)
        result["total_last_month"] = round(result["total_last_month"], 2)

        return result

    def _get_ai_service_costs(self, now):
        """Get cost breakdown for each AI/ML service (current and last month)."""
        services = []
        try:
            # Current month
            start_current = now.replace(day=1).strftime('%Y-%m-%d')
            end_current = now.strftime('%Y-%m-%d')
            if start_current == end_current:
                end_current = (now + timedelta(days=1)).strftime('%Y-%m-%d')

            # Last month
            first_of_month = now.replace(day=1)
            end_last = first_of_month.strftime('%Y-%m-%d')
            start_last = (first_of_month - timedelta(days=1)).replace(day=1).strftime('%Y-%m-%d')

            # Query current month AI/ML costs
            r_current = self.ce.get_cost_and_usage(
                TimePeriod={'Start': start_current, 'End': end_current},
                Granularity='MONTHLY',
                Metrics=['UnblendedCost'],
                GroupBy=[{'Type': 'DIMENSION', 'Key': 'SERVICE'}],
                Filter={'Dimensions': {'Key': 'SERVICE', 'Values': self.AI_ML_SERVICES}}
            )

            current_costs = {}
            for result in r_current.get('ResultsByTime', []):
                for group in result.get('Groups', []):
                    svc_name = group['Keys'][0]
                    cost = float(group['Metrics']['UnblendedCost']['Amount'])
                    current_costs[svc_name] = round(cost, 4)

            # Query last month AI/ML costs
            r_last = self.ce.get_cost_and_usage(
                TimePeriod={'Start': start_last, 'End': end_last},
                Granularity='MONTHLY',
                Metrics=['UnblendedCost'],
                GroupBy=[{'Type': 'DIMENSION', 'Key': 'SERVICE'}],
                Filter={'Dimensions': {'Key': 'SERVICE', 'Values': self.AI_ML_SERVICES}}
            )

            last_costs = {}
            for result in r_last.get('ResultsByTime', []):
                for group in result.get('Groups', []):
                    svc_name = group['Keys'][0]
                    cost = float(group['Metrics']['UnblendedCost']['Amount'])
                    last_costs[svc_name] = round(cost, 4)

            # Combine into service list
            all_services = set(list(current_costs.keys()) + list(last_costs.keys()))
            for svc in self.AI_ML_SERVICES:
                current = current_costs.get(svc, 0)
                last = last_costs.get(svc, 0)
                if current > 0 or last > 0 or svc in all_services:
                    change_pct = 0
                    if last > 0:
                        change_pct = round(((current - last) / last) * 100, 1)
                    services.append({
                        "service": svc,
                        "current_month": round(current, 2),
                        "last_month": round(last, 2),
                        "change_pct": change_pct,
                    })

            services.sort(key=lambda x: x['current_month'], reverse=True)
        except Exception as e:
            return [{"service": "Error", "current_month": 0, "last_month": 0, "change_pct": 0, "error": str(e)}]

        return services

    def _get_ai_monthly_trend(self, now):
        """Get 6-month AI/ML cost trend."""
        try:
            start = (now - timedelta(days=180)).replace(day=1).strftime('%Y-%m-%d')
            end = now.strftime('%Y-%m-%d')

            r = self.ce.get_cost_and_usage(
                TimePeriod={'Start': start, 'End': end},
                Granularity='MONTHLY',
                Metrics=['UnblendedCost'],
                Filter={'Dimensions': {'Key': 'SERVICE', 'Values': self.AI_ML_SERVICES}}
            )

            months = []
            for result in r.get('ResultsByTime', []):
                months.append({
                    "month": result['TimePeriod']['Start'][:7],
                    "cost": round(float(result['Total']['UnblendedCost']['Amount']), 2)
                })
            return months
        except Exception:
            return []

    def _get_sagemaker_inventory(self):
        """Get SageMaker resource inventory for the current region."""
        sm = boto3.client('sagemaker', region_name=self.region)
        inventory = {
            "endpoints": [],
            "training_jobs": [],
            "notebook_instances": [],
            "models_count": 0,
        }

        try:
            # Endpoints
            r = sm.list_endpoints(MaxResults=30, StatusEquals='InService')
            for ep in r.get('Endpoints', []):
                inventory["endpoints"].append({
                    "name": ep.get('EndpointName', ''),
                    "status": ep.get('EndpointStatus', ''),
                    "created": ep.get('CreationTime', '').isoformat() if hasattr(ep.get('CreationTime', ''), 'isoformat') else str(ep.get('CreationTime', '')),
                })
        except Exception:
            pass

        try:
            # Recent training jobs (last 30 days)
            r = sm.list_training_jobs(
                MaxResults=20,
                StatusEquals='Completed',
                SortBy='CreationTime',
                SortOrder='Descending'
            )
            for job in r.get('TrainingJobSummaries', []):
                inventory["training_jobs"].append({
                    "name": job.get('TrainingJobName', ''),
                    "status": job.get('TrainingJobStatus', ''),
                    "created": job.get('CreationTime', '').isoformat() if hasattr(job.get('CreationTime', ''), 'isoformat') else str(job.get('CreationTime', '')),
                })
        except Exception:
            pass

        try:
            # Notebook instances
            r = sm.list_notebook_instances(MaxResults=20)
            for nb in r.get('NotebookInstances', []):
                inventory["notebook_instances"].append({
                    "name": nb.get('NotebookInstanceName', ''),
                    "status": nb.get('NotebookInstanceStatus', ''),
                    "instance_type": nb.get('InstanceType', ''),
                })
        except Exception:
            pass

        try:
            # Models count
            r = sm.list_models(MaxResults=100)
            inventory["models_count"] = len(r.get('Models', []))
        except Exception:
            pass

        return inventory

    def _get_bedrock_info(self):
        """Get Bedrock foundation model info."""
        info = {"models": [], "available": False}
        try:
            bedrock = boto3.client('bedrock', region_name=self.region)
            r = bedrock.list_foundation_models()
            models = r.get('modelSummaries', [])
            info["available"] = True
            info["total_models"] = len(models)
            # Group by provider
            providers = {}
            for m in models:
                provider = m.get('providerName', 'Unknown')
                if provider not in providers:
                    providers[provider] = 0
                providers[provider] += 1
            info["by_provider"] = [{"provider": k, "count": v} for k, v in sorted(providers.items(), key=lambda x: x[1], reverse=True)]
        except Exception as e:
            info["error"] = str(e)

        return info

    def _get_ai_forecast(self, now):
        """Get cost forecast for AI/ML services."""
        try:
            start = now.strftime('%Y-%m-%d')
            next_month = (now.replace(day=28) + timedelta(days=4)).replace(day=1)
            end = next_month.strftime('%Y-%m-%d')
            if start >= end:
                return {"total": 0, "note": "End of month"}

            r = self.ce.get_cost_forecast(
                TimePeriod={'Start': start, 'End': end},
                Granularity='MONTHLY',
                Metric='UNBLENDED_COST',
                Filter={'Dimensions': {'Key': 'SERVICE', 'Values': self.AI_ML_SERVICES}}
            )
            return {"total": round(float(r['Total']['Amount']), 2)}
        except Exception as e:
            return {"total": 0, "error": str(e)}

    # ------------------------------------------------------------------ #
    # Tech Debt & Licensing
    # ------------------------------------------------------------------ #

    # ------------------------------------------------------------------
    # AI Unit Economics (real data only; every fetcher is never-throw)
    # ------------------------------------------------------------------
    @staticmethod
    def _ue_window(now):
        """Trailing window [start, end). End is today (exclusive) so CE and
        CloudWatch cover identical whole days."""
        end = now.replace(hour=0, minute=0, second=0, microsecond=0)
        start = end - timedelta(days=UE_WINDOW_DAYS)
        return start, end

    @staticmethod
    def _ue_safe_ratio(num, den):
        """num/den, or None when either is missing or den <= 0."""
        try:
            if num is None or den is None or den <= 0:
                return None
            return num / den
        except Exception:
            return None

    @staticmethod
    def _ue_norm(text):
        return re.sub(r'[^a-z0-9]', '', (text or '').lower())

    def _ue_empty_usage(self):
        return {
            "has_data": False, "models": [],
            "totals": {"invocations": 0.0, "input_tokens": 0.0,
                       "output_tokens": 0.0, "total_tokens": 0.0},
            "avg_latency_ms": None, "avg_ttft_ms": None,
            "daily": [], "daily_has_data": False,
            "latency_has_data": False, "ttft_has_data": False,
        }

    def _ue_empty_cost(self):
        return {
            "has_data": False, "bedrock_model_cost": 0.0, "agentcore_cost": 0.0,
            "total_cost": 0.0, "usage_types": [], "by_model": [],
            "unmapped_cost": 0.0, "input_cost": 0.0, "output_cost": 0.0,
            "daily": [], "daily_has_data": False, "agentcore_has_data": False,
            "region_mismatch": False,
        }

    def _ue_fetch_bedrock_usage(self, start, end, errors):
        """CloudWatch AWS/Bedrock per-ModelId usage over the window."""
        usage = self._ue_empty_usage()
        try:
            cw = boto3.client('cloudwatch', region_name=self.region)
            start_utc = start.replace(tzinfo=timezone.utc)
            end_utc = end.replace(tzinfo=timezone.utc)

            model_ids = set()
            pager = cw.get_paginator('list_metrics')
            for page in pager.paginate(Namespace=UE_BEDROCK_NAMESPACE):
                for metric in page.get('Metrics', []):
                    dims = metric.get('Dimensions', [])
                    # Only the single-dimension ModelId series, otherwise
                    # values would be double counted.
                    if len(dims) == 1 and dims[0].get('Name') == UE_MODEL_DIMENSION:
                        model_ids.add(dims[0].get('Value'))

            def stats(model_id, metric_name, statistics):
                resp = cw.get_metric_statistics(
                    Namespace=UE_BEDROCK_NAMESPACE, MetricName=metric_name,
                    Dimensions=[{'Name': UE_MODEL_DIMENSION, 'Value': model_id}],
                    StartTime=start_utc, EndTime=end_utc,
                    Period=UE_CW_PERIOD_SECONDS, Statistics=statistics)
                return resp.get('Datapoints', [])

            def weighted_avg(points):
                num = sum(p.get('Average', 0) * p.get('SampleCount', 0) for p in points)
                den = sum(p.get('SampleCount', 0) for p in points)
                return (num / den) if den > 0 else None, den

            daily = {}
            lat_num = lat_den = ttft_num = ttft_den = 0.0
            for model_id in sorted(m for m in model_ids if m):
                inv_pts = stats(model_id, UE_METRIC_INVOCATIONS, ['Sum'])
                in_pts = stats(model_id, UE_METRIC_INPUT_TOKENS, ['Sum'])
                out_pts = stats(model_id, UE_METRIC_OUTPUT_TOKENS, ['Sum'])
                lat_pts = stats(model_id, UE_METRIC_LATENCY, ['Average', 'SampleCount'])
                ttft_pts = stats(model_id, UE_METRIC_TTFT, ['Average', 'SampleCount'])

                for pts, key in ((inv_pts, 'invocations'), (in_pts, 'input_tokens'),
                                 (out_pts, 'output_tokens')):
                    for p in pts:
                        day = p['Timestamp'].strftime('%Y-%m-%d')
                        row = daily.setdefault(day, {"date": day, "invocations": 0.0,
                                                     "input_tokens": 0.0, "output_tokens": 0.0})
                        row[key] += float(p.get('Sum', 0))

                inv = sum(float(p.get('Sum', 0)) for p in inv_pts)
                tin = sum(float(p.get('Sum', 0)) for p in in_pts)
                tout = sum(float(p.get('Sum', 0)) for p in out_pts)
                lat, lat_n = weighted_avg(lat_pts)
                ttft, ttft_n = weighted_avg(ttft_pts)
                if lat is not None:
                    lat_num += lat * lat_n
                    lat_den += lat_n
                if ttft is not None:
                    ttft_num += ttft * ttft_n
                    ttft_den += ttft_n
                if inv <= 0 and tin <= 0 and tout <= 0:
                    continue  # model with no traffic in the window
                usage["models"].append({
                    "model_id": model_id, "invocations": inv,
                    "input_tokens": tin, "output_tokens": tout,
                    "total_tokens": tin + tout,
                    "avg_latency_ms": lat, "avg_ttft_ms": ttft,
                })

            tot = usage["totals"]
            for m in usage["models"]:
                tot["invocations"] += m["invocations"]
                tot["input_tokens"] += m["input_tokens"]
                tot["output_tokens"] += m["output_tokens"]
            tot["total_tokens"] = tot["input_tokens"] + tot["output_tokens"]
            usage["has_data"] = tot["invocations"] > 0
            if lat_den > 0:
                usage["avg_latency_ms"] = lat_num / lat_den
                usage["latency_has_data"] = True
            if ttft_den > 0:
                usage["avg_ttft_ms"] = ttft_num / ttft_den
                usage["ttft_has_data"] = True
            for day in sorted(daily):
                row = daily[day]
                row["total_tokens"] = row["input_tokens"] + row["output_tokens"]
                usage["daily"].append(row)
            usage["daily_has_data"] = any(
                r["invocations"] > 0 or r["total_tokens"] > 0 for r in usage["daily"])
        except Exception as exc:
            errors.append('bedrock_usage: %s' % exc)
            usage = self._ue_empty_usage()
        return usage

    def _ue_ce_service_filter(self, service):
        return {'And': [
            self._usage_filter(),
            {'Dimensions': {'Key': 'REGION', 'Values': [self.region]}},
            {'Dimensions': {'Key': 'SERVICE', 'Values': [service]}},
        ]}

    def _ue_ce_pages(self, **kwargs):
        """Yield every ResultsByTime row across CE pages."""
        token = None
        while True:
            call = dict(kwargs)
            if token:
                call['NextPageToken'] = token
            resp = self.ce.get_cost_and_usage(**call)
            for row in resp.get('ResultsByTime', []):
                yield row
            token = resp.get('NextPageToken')
            if not token:
                break

    def _ue_fetch_bedrock_cost(self, start, end, errors):
        """Gross Bedrock model cost by usage type, aggregated across periods."""
        out = {"usage_types": {}, "daily": {}, "ok": False}
        try:
            for row in self._ue_ce_pages(
                    TimePeriod={'Start': start.strftime('%Y-%m-%d'),
                                'End': end.strftime('%Y-%m-%d')},
                    Granularity='DAILY', Metrics=['UnblendedCost'],
                    Filter=self._ue_ce_service_filter(UE_BEDROCK_SERVICE),
                    GroupBy=[{'Type': 'DIMENSION', 'Key': 'USAGE_TYPE'}]):
                day = row.get('TimePeriod', {}).get('Start')
                for g in row.get('Groups', []):
                    amt = float(g['Metrics']['UnblendedCost']['Amount'])
                    ut = g['Keys'][0]
                    out["usage_types"][ut] = out["usage_types"].get(ut, 0.0) + amt
                    if day:
                        out["daily"][day] = out["daily"].get(day, 0.0) + amt
            out["ok"] = True
        except Exception as exc:
            errors.append('bedrock_cost: %s' % exc)
        return out

    def _ue_fetch_agentcore_cost(self, start, end, errors):
        """Gross Bedrock AgentCore cost summed across all periods."""
        total = 0.0
        try:
            for row in self._ue_ce_pages(
                    TimePeriod={'Start': start.strftime('%Y-%m-%d'),
                                'End': end.strftime('%Y-%m-%d')},
                    Granularity='DAILY', Metrics=['UnblendedCost'],
                    Filter=self._ue_ce_service_filter(UE_AGENTCORE_SERVICE)):
                total += float(row.get('Total', {}).get('UnblendedCost', {}).get('Amount', 0))
        except Exception as exc:
            errors.append('agentcore_cost: %s' % exc)
            total = 0.0
        return total

    _UE_USAGE_RE = re.compile(r'^(?:[A-Z]{2,5}\d+-)?(.+?)-(input|output)-tokens', re.IGNORECASE)

    def _ue_map_usage_types(self, usage_types, model_ids):
        """Map CE usage types to CloudWatch ModelIds by normalised substring.
        Returns (usage_type_rows, by_model_rows, unmapped_cost)."""
        norm_ids = [(m, self._ue_norm(m)) for m in model_ids]
        rows = []
        by_model = {}
        unmapped = 0.0
        for ut, cost in sorted(usage_types.items()):
            match = self._UE_USAGE_RE.match(ut)
            direction = match.group(2).lower() if match else 'other'
            model_id = None
            if match:
                token = self._ue_norm(match.group(1))
                hits = [m for m, n in norm_ids if token and token in n]
                if len(hits) == 1:
                    model_id = hits[0]
            rows.append({"usage_type": ut, "cost": cost,
                         "direction": direction, "model_id": model_id})
            if model_id is None:
                unmapped += cost
            else:
                bm = by_model.setdefault(model_id, {"model_id": model_id, "cost": 0.0,
                                                    "input_cost": 0.0, "output_cost": 0.0})
                bm["cost"] += cost
                if direction == 'input':
                    bm["input_cost"] += cost
                elif direction == 'output':
                    bm["output_cost"] += cost
        return rows, sorted(by_model.values(), key=lambda r: -r["cost"]), unmapped

    def _ue_fetch_gpu(self, start, end, errors):
        """Real GPUUtilization from SageMaker endpoints, else no data."""
        gpu = {"has_data": False, "endpoints": [], "avg_gpu_utilization": None}
        try:
            sm = boto3.client('sagemaker', region_name=self.region)
            cw = boto3.client('cloudwatch', region_name=self.region)
            start_utc = start.replace(tzinfo=timezone.utc)
            end_utc = end.replace(tzinfo=timezone.utc)
            num = den = 0.0
            for page in sm.get_paginator('list_endpoints').paginate(StatusEquals='InService'):
                for ep in page.get('Endpoints', []):
                    name = ep.get('EndpointName')
                    desc = sm.describe_endpoint(EndpointName=name)
                    for variant in desc.get('ProductionVariants', []):
                        vname = variant.get('VariantName')
                        resp = cw.get_metric_statistics(
                            Namespace=UE_SAGEMAKER_NAMESPACE, MetricName=UE_GPU_METRIC,
                            Dimensions=[{'Name': 'EndpointName', 'Value': name},
                                        {'Name': 'VariantName', 'Value': vname}],
                            StartTime=start_utc, EndTime=end_utc,
                            Period=UE_CW_PERIOD_SECONDS,
                            Statistics=['Average', 'SampleCount'])
                        pts = resp.get('Datapoints', [])
                        n = sum(p.get('SampleCount', 0) for p in pts)
                        if n > 0:
                            avg = sum(p.get('Average', 0) * p.get('SampleCount', 0) for p in pts) / n
                            gpu["endpoints"].append({"endpoint": name, "variant": vname,
                                                     "avg_gpu_utilization": avg})
                            num += avg * n
                            den += n
            if den > 0:
                gpu["avg_gpu_utilization"] = num / den
                gpu["has_data"] = True
        except Exception as exc:
            errors.append('gpu: %s' % exc)
            gpu = {"has_data": False, "endpoints": [], "avg_gpu_utilization": None}
        return gpu

    def _ue_compute_metrics(self, usage, cost):
        """Ratios from real numerator/denominator; missing/zero -> has_data False."""
        no = {"has_data": False}
        cpi = {"has_data": False, "value": None, "numerator": None,
               "denominator": None, "by_model": []}
        cpt = {"has_data": False, "per_1k": None, "per_1m": None, "total_tokens": None,
               "numerator": None, "input_per_1k": None, "output_per_1k": None, "by_model": []}
        if cost["has_data"] and not cost["region_mismatch"]:
            num = cost["bedrock_model_cost"]
            inv = usage["totals"]["invocations"]
            val = self._ue_safe_ratio(num, inv)
            if val is not None:
                cpi.update(has_data=True, value=val, numerator=num, denominator=inv)
            tokens = usage["totals"]["total_tokens"]
            per_tok = self._ue_safe_ratio(num, tokens)
            if per_tok is not None:
                cpt.update(has_data=True, per_1k=per_tok * UE_TOKENS_PER_1K,
                           per_1m=per_tok * UE_TOKENS_PER_1M,
                           total_tokens=tokens, numerator=num)
                i = self._ue_safe_ratio(cost["input_cost"], usage["totals"]["input_tokens"])
                o = self._ue_safe_ratio(cost["output_cost"], usage["totals"]["output_tokens"])
                cpt["input_per_1k"] = i * UE_TOKENS_PER_1K if i is not None else None
                cpt["output_per_1k"] = o * UE_TOKENS_PER_1K if o is not None else None
            models = {m["model_id"]: m for m in usage["models"]}
            for bm in cost["by_model"]:
                m = models.get(bm["model_id"])
                if not m:
                    continue
                v = self._ue_safe_ratio(bm["cost"], m["invocations"])
                if v is not None:
                    cpi["by_model"].append({"model_id": bm["model_id"], "value": v,
                                            "numerator": bm["cost"],
                                            "denominator": m["invocations"]})
                t = self._ue_safe_ratio(bm["cost"], m["total_tokens"])
                if t is not None:
                    bi = self._ue_safe_ratio(bm["input_cost"], m["input_tokens"])
                    bo = self._ue_safe_ratio(bm["output_cost"], m["output_tokens"])
                    cpt["by_model"].append({
                        "model_id": bm["model_id"],
                        "per_1k": t * UE_TOKENS_PER_1K, "per_1m": t * UE_TOKENS_PER_1M,
                        "input_per_1k": bi * UE_TOKENS_PER_1K if bi is not None else None,
                        "output_per_1k": bo * UE_TOKENS_PER_1K if bo is not None else None})
        return {"cost_per_inference": cpi, "cost_per_token": cpt,
                "cost_per_user": dict(no), "revenue_per_user": dict(no),
                "gross_margin": dict(no), "cost_per_outcome": dict(no)}

    def _get_ai_unit_economics(self, now):
        """Never-throw orchestrator for the AI Unit Economics snapshot key."""
        errors = []
        try:
            start, end = self._ue_window(now)
            usage = self._ue_fetch_bedrock_usage(start, end, errors)
            cost = self._ue_empty_cost()
            ce_cost = self._ue_fetch_bedrock_cost(start, end, errors)
            agentcore = self._ue_fetch_agentcore_cost(start, end, errors)
            model_cost = sum(ce_cost["usage_types"].values())
            rows, by_model, unmapped = self._ue_map_usage_types(
                ce_cost["usage_types"], [m["model_id"] for m in usage["models"]])
            cost.update(
                bedrock_model_cost=model_cost, agentcore_cost=agentcore,
                total_cost=model_cost + agentcore, usage_types=rows,
                by_model=by_model, unmapped_cost=unmapped,
                input_cost=sum(r["cost"] for r in rows if r["direction"] == 'input'),
                output_cost=sum(r["cost"] for r in rows if r["direction"] == 'output'),
                daily=[{"date": d, "cost": c} for d, c in sorted(ce_cost["daily"].items())],
                agentcore_has_data=agentcore > 0)
            cost["daily_has_data"] = any(r["cost"] > 0 for r in cost["daily"])
            cost["has_data"] = ce_cost["ok"] and model_cost > 0
            cost["region_mismatch"] = (not cost["has_data"]) and usage["has_data"]
            gpu = self._ue_fetch_gpu(start, end, errors)
            metrics = self._ue_compute_metrics(usage, cost)
            cost_ok = cost["has_data"] and not cost["region_mismatch"]
            charts = {
                "daily_usage": usage["daily_has_data"],
                "token_split": usage["totals"]["total_tokens"] > 0,
                "cost_by_model": cost_ok and any(b["cost"] > 0 for b in cost["by_model"]),
                "unit_cost_by_model": bool(metrics["cost_per_inference"]["by_model"]
                                           or metrics["cost_per_token"]["by_model"]),
                "latency_by_model": any(m["avg_latency_ms"] is not None for m in usage["models"]),
                "daily_cost": cost["daily_has_data"],
            }
            return {
                "window": {"days": UE_WINDOW_DAYS, "start": start.strftime('%Y-%m-%d'),
                           "end": end.strftime('%Y-%m-%d'), "region": self.region},
                "no_data_message": UE_NO_DATA,
                "usage": usage, "cost": cost, "gpu": gpu,
                "metrics": metrics, "charts": charts, "errors": errors,
            }
        except Exception as exc:
            errors.append('orchestrator: %s' % exc)
            usage = self._ue_empty_usage()
            cost = self._ue_empty_cost()
            return {
                "window": {"days": UE_WINDOW_DAYS, "start": None, "end": None,
                           "region": getattr(self, 'region', None)},
                "no_data_message": UE_NO_DATA,
                "usage": usage, "cost": cost,
                "gpu": {"has_data": False, "endpoints": [], "avg_gpu_utilization": None},
                "metrics": self._ue_compute_metrics(usage, cost),
                "charts": {k: False for k in ("daily_usage", "token_split", "cost_by_model",
                                              "unit_cost_by_model", "latency_by_model",
                                              "daily_cost")},
                "errors": errors,
            }

    # --- AI Anomalies Detection (live data only) -------------------------------
    AI_ANOMALY_WINDOW_DAYS = 60
    AI_ANOMALY_SPIKE_RATIO = 3.0       # day >= 3x the median of the other active days
    AI_ANOMALY_MIN_ACTIVE_DAYS = 4     # need this many active days to form a baseline
    AI_ANOMALY_NEW_MODEL_DAYS = 30     # a model first seen within this many days is "new"
    AI_ANOMALY_SHIFT_PTS = 20.0        # share-of-token shift (percentage points) worth flagging
    _AI_SERVICE_KEYWORDS = ('bedrock', 'sagemaker', 'rekognition', 'comprehend', 'textract', 'polly',
                            'translate', 'transcribe', 'lex', 'personalize', 'forecast', 'kendra',
                            'codewhisperer', 'amazon q', 'agentcore', 'opensearch')

    @staticmethod
    def _median(vals):
        v = sorted(vals)
        n = len(v)
        if not n:
            return None
        return v[n // 2] if n % 2 else (v[n // 2 - 1] + v[n // 2]) / 2.0

    def _spikes(self, daily, key_fmt=None, min_value=0.0):
        """daily: {date: value}. Returns [(date, value, baseline, ratio)] for spike days."""
        active = {d: v for d, v in daily.items() if v and v > 0}
        out = []
        if len(active) < self.AI_ANOMALY_MIN_ACTIVE_DAYS:
            return out
        for d, v in sorted(active.items()):
            others = [x for dd, x in active.items() if dd != d]
            base = self._median(others)
            if base and base > 0 and v >= base * self.AI_ANOMALY_SPIKE_RATIO and v >= min_value:
                out.append((d, v, base, v / base))
        return out

    def _get_ai_anomalies(self, now, ue):
        errors = []
        W = self.AI_ANOMALY_WINDOW_DAYS
        end = now.replace(hour=0, minute=0, second=0, microsecond=0)
        start = end - timedelta(days=W)
        out = {"has_data": False, "region": self.region,
               "window": {"start": start.strftime('%Y-%m-%d'), "end": end.strftime('%Y-%m-%d'), "days": W},
               "rules": {"spike_ratio": self.AI_ANOMALY_SPIKE_RATIO,
                         "min_active_days": self.AI_ANOMALY_MIN_ACTIVE_DAYS,
                         "new_model_days": self.AI_ANOMALY_NEW_MODEL_DAYS,
                         "shift_pts": self.AI_ANOMALY_SHIFT_PTS},
               "token_spikes": [], "model_changes": [], "model_shift": [], "reliability": [],
               "cost_spikes": [], "ce_anomalies": [], "summary": {}, "errors": errors}
        start_utc = start.replace(tzinfo=timezone.utc)
        end_utc = end.replace(tzinfo=timezone.utc)
        cw = boto3.client('cloudwatch', region_name=self.region)

        # --- per-model daily series from CloudWatch AWS/Bedrock
        model_ids = set()
        try:
            for page in cw.get_paginator('list_metrics').paginate(Namespace=UE_BEDROCK_NAMESPACE):
                for m in page.get('Metrics', []):
                    d = m.get('Dimensions', [])
                    if len(d) == 1 and d[0].get('Name') == UE_MODEL_DIMENSION:
                        model_ids.add(d[0].get('Value'))
        except Exception as exc:
            errors.append('list_metrics: %s' % exc)

        def series(model_id, metric):
            resp = cw.get_metric_statistics(
                Namespace=UE_BEDROCK_NAMESPACE, MetricName=metric,
                Dimensions=[{'Name': UE_MODEL_DIMENSION, 'Value': model_id}],
                StartTime=start_utc, EndTime=end_utc, Period=86400, Statistics=['Sum'])
            return {p['Timestamp'].strftime('%Y-%m-%d'): float(p.get('Sum', 0))
                    for p in resp.get('Datapoints', [])}

        tokens = {}      # model -> {date: tokens}
        invs = {}
        rel = {}
        for mid in sorted(m for m in model_ids if m):
            try:
                inp = series(mid, UE_METRIC_INPUT_TOKENS)
                outp = series(mid, UE_METRIC_OUTPUT_TOKENS)
                inv = series(mid, UE_METRIC_INVOCATIONS)
                days = set(inp) | set(outp)
                tokens[mid] = {d: inp.get(d, 0.0) + outp.get(d, 0.0) for d in days}
                invs[mid] = inv
                rel[mid] = {
                    "throttles": series(mid, 'InvocationThrottles'),
                    "client_errors": series(mid, 'InvocationClientErrors'),
                    "server_errors": series(mid, 'InvocationServerErrors')}
            except Exception as exc:
                errors.append('series %s: %s' % (mid, exc))
        tokens = {m: t for m, t in tokens.items() if sum(t.values()) > 0}

        # --- token consumption spikes (all models, then per model)
        total_daily = {}
        for m, t in tokens.items():
            for d, v in t.items():
                total_daily[d] = total_daily.get(d, 0.0) + v
        for d, v, base, ratio in self._spikes(total_daily):
            out["token_spikes"].append({"date": d, "scope": "All models", "tokens": v,
                                        "baseline": base, "ratio": ratio})
        if len(tokens) > 1:
            for m, t in tokens.items():
                for d, v, base, ratio in self._spikes(t):
                    out["token_spikes"].append({"date": d, "scope": m, "tokens": v,
                                                "baseline": base, "ratio": ratio})
        out["token_spikes"].sort(key=lambda r: (r["date"], r["scope"]), reverse=True)
        out["daily_tokens"] = [{"date": d, "tokens": v} for d, v in sorted(total_daily.items())]
        out["baseline_daily_tokens"] = self._median([v for v in total_daily.values() if v > 0])

        # --- cost per 1K tokens by model (60-day Cost Explorer, mapped usage types)
        cost_per_1k = {}
        daily_cost = {}
        try:
            ce_cost = self._ue_fetch_bedrock_cost(start, end, errors)
            daily_cost = ce_cost.get("daily", {})
            _, by_model, _ = self._ue_map_usage_types(ce_cost["usage_types"], list(tokens))
            for b in by_model:
                tot = sum(tokens.get(b['model_id'], {}).values())
                if tot > 0 and b['cost'] > 0:
                    cost_per_1k[b['model_id']] = b['cost'] / tot * 1000
        except Exception as exc:
            errors.append('cost_by_model: %s' % exc)

        # --- unexpected model changes
        all_tokens = tokens
        tokens = {m: t for m, t in all_tokens.items()
                  if not any(k in m.lower() for k in ('embed', 'rerank'))}   # generation models only
        first_seen = {m: min((d for d, v in t.items() if v > 0)) for m, t in tokens.items()}
        cutoff = (end - timedelta(days=self.AI_ANOMALY_NEW_MODEL_DAYS)).strftime('%Y-%m-%d')
        earliest_any = min(first_seen.values()) if first_seen else None
        for m, fs in sorted(first_seen.items(), key=lambda x: x[1], reverse=True):
            if fs < cutoff or earliest_any is None or fs <= earliest_any:
                continue
            prior = {pm: sum(v for d, v in pt.items() if d < fs) for pm, pt in tokens.items() if pm != m}
            prior = {pm: v for pm, v in prior.items() if v > 0}
            prev_model = max(prior, key=prior.get) if prior else None
            new_c = cost_per_1k.get(m)
            old_c = cost_per_1k.get(prev_model) if prev_model else None
            change = ((new_c - old_c) / old_c * 100) if (new_c is not None and old_c) else None
            verdict = None
            if change is not None:
                verdict = 'Higher-cost model' if change > 0 else 'Lower-cost model'
            out["model_changes"].append({
                "model_id": m, "first_seen": fs, "tokens": sum(tokens[m].values()),
                "replaces": prev_model, "cost_per_1k": new_c, "prior_cost_per_1k": old_c,
                "cost_change_pct": change, "verdict": verdict})
        # traffic share shift: last 7 days vs the earlier part of the window
        recent_cut = (end - timedelta(days=7)).strftime('%Y-%m-%d')
        rec = {m: sum(v for d, v in t.items() if d >= recent_cut) for m, t in tokens.items()}
        old = {m: sum(v for d, v in t.items() if d < recent_cut) for m, t in tokens.items()}
        rt, ot = sum(rec.values()), sum(old.values())
        if rt > 0 and ot > 0:
            for m in tokens:
                rs, os_ = rec[m] / rt * 100, old[m] / ot * 100
                if abs(rs - os_) >= 1:
                    out["model_shift"].append({
                        "model_id": m, "recent_share": rs, "prior_share": os_, "delta_pts": rs - os_,
                        "cost_per_1k": cost_per_1k.get(m),
                        "flag": (rs - os_) >= self.AI_ANOMALY_SHIFT_PTS})
            out["model_shift"].sort(key=lambda r: -abs(r["delta_pts"]))

        # --- errors / throttling
        for m in sorted(rel):
            s = {k: sum(v.values()) for k, v in rel[m].items()}
            inv = sum(invs.get(m, {}).values())
            if sum(s.values()) > 0:
                bad = sum(s.values())
                out["reliability"].append({
                    "model_id": m, "invocations": inv, "throttles": s["throttles"],
                    "client_errors": s["client_errors"], "server_errors": s["server_errors"],
                    "error_rate": (bad / inv * 100) if inv > 0 else None})

        # --- daily Bedrock cost spikes
        for d, v, base, ratio in self._spikes(daily_cost, min_value=0.01):
            out["cost_spikes"].append({"date": d, "cost": v, "baseline": base, "ratio": ratio})
        out["cost_spikes"].sort(key=lambda r: r["date"], reverse=True)

        # --- Cost Explorer anomaly detection restricted to AI services
        try:
            r = self.ce.get_anomalies(
                DateInterval={'StartDate': start.strftime('%Y-%m-%d'), 'EndDate': end.strftime('%Y-%m-%d')},
                MaxResults=100)
            for a in r.get('Anomalies', []):
                causes = a.get('RootCauses', []) or []
                services = sorted({c.get('Service') for c in causes if c.get('Service')})
                if not any(k in s.lower() for s in services for k in self._AI_SERVICE_KEYWORDS):
                    continue
                imp = a.get('Impact', {}) or {}
                out["ce_anomalies"].append({
                    "start": a.get('AnomalyStartDate', '')[:10], "end": a.get('AnomalyEndDate', '')[:10],
                    "services": services, "total_impact": float(imp.get('TotalImpact', 0) or 0),
                    "max_impact": float(imp.get('MaxImpact', 0) or 0),
                    "score": (a.get('AnomalyScore') or {}).get('MaxScore')})
            out["ce_anomalies"].sort(key=lambda r: r["start"], reverse=True)
        except Exception as exc:
            errors.append('ce_anomalies: %s' % exc)

        out["summary"] = {
            "token_spikes": len(out["token_spikes"]),
            "model_changes": len(out["model_changes"]),
            "higher_cost_changes": sum(1 for m in out["model_changes"] if m["verdict"] == 'Higher-cost model'),
            "other": len(out["reliability"]) + len(out["cost_spikes"]) + len(out["ce_anomalies"]) +
                     sum(1 for s in out["model_shift"] if s["flag"]),
            "models_observed": len(all_tokens), "active_days": len([v for v in total_daily.values() if v > 0])}
        out["has_data"] = bool(all_tokens or out["ce_anomalies"] or out["cost_spikes"])
        return out

    # --- Governance tab card sections (live data only) -------------------------
    def _get_governance_details(self, now, base):
        """Detail for each Governance card: allocation tags, chargeback/showback,
        Savings Plans, forecast and Cost & Usage Reports. Every sub-section is
        isolated so a denied API only empties that section."""
        errors = []
        usage_f = self._usage_filter()
        month_start = now.replace(day=1).strftime('%Y-%m-%d')
        tomorrow = (now + timedelta(days=1)).strftime('%Y-%m-%d')
        out = {"errors": errors, "tags": [], "chargeback": [], "savings_plans": {},
               "forecast": {}, "cur": {"reports": [], "exports": []}}

        # Active cost allocation tags
        try:
            token = None
            while True:
                kw = {'Status': 'Active', 'MaxResults': 100}
                if token:
                    kw['NextToken'] = token
                resp = self.ce.list_cost_allocation_tags(**kw)
                for t in resp.get('CostAllocationTags', []):
                    out["tags"].append({"key": t.get('TagKey'), "type": t.get('Type'),
                                        "status": t.get('Status'),
                                        "last_updated": str(t.get('LastUpdatedDate', ''))[:10]})
                token = resp.get('NextToken')
                if not token:
                    break
        except Exception as exc:
            errors.append('tags: %s' % exc)

        # Chargeback / showback: current-month gross usage cost per active tag value
        try:
            keys = [t['key'] for t in out["tags"] if t.get('type') == 'UserDefined'][:6]
            for key in keys:
                tagged = untagged = 0.0
                values = {}
                for row in self._ue_ce_pages(
                        TimePeriod={'Start': month_start, 'End': tomorrow},
                        Granularity='MONTHLY', Metrics=['UnblendedCost'], Filter=usage_f,
                        GroupBy=[{'Type': 'TAG', 'Key': key}]):
                    for g in row.get('Groups', []):
                        val = g['Keys'][0].split('$', 1)[-1]
                        amt = float(g['Metrics']['UnblendedCost']['Amount'])
                        if val:
                            tagged += amt
                            values[val] = values.get(val, 0.0) + amt
                        else:
                            untagged += amt
                total = tagged + untagged
                out["chargeback"].append({
                    "tag_key": key, "tagged_cost": tagged, "untagged_cost": untagged,
                    "allocated_pct": (tagged / total * 100) if total > 0 else None,
                    "values": [{"value": v, "cost": c,
                                "share": (c / total * 100) if total > 0 else None}
                               for v, c in sorted(values.items(), key=lambda x: -x[1])[:10]]})
        except Exception as exc:
            errors.append('chargeback: %s' % exc)

        # Savings Plans: coverage by service + utilization (last 30 days)
        sp = {"coverage_by_service": [], "utilization": None}
        start = (now - timedelta(days=30)).strftime('%Y-%m-%d')
        end = now.strftime('%Y-%m-%d')
        try:
            r = self.ce.get_savings_plans_coverage(
                TimePeriod={'Start': start, 'End': end}, Granularity='MONTHLY',
                GroupBy=[{'Type': 'DIMENSION', 'Key': 'SERVICE'}])
            agg = {}
            for item in r.get('SavingsPlansCoverages', []):
                svc = (item.get('Attributes') or {}).get('SERVICE', 'Unknown')
                cov = item.get('Coverage', {})
                a = agg.setdefault(svc, {"service": svc, "on_demand": 0.0, "covered": 0.0})
                a["on_demand"] += float(cov.get('OnDemandCost', 0))
                a["covered"] += float(cov.get('SpendCoveredBySavingsPlans', 0))
            for a in agg.values():
                tot = a["on_demand"] + a["covered"]
                a["coverage_pct"] = (a["covered"] / tot * 100) if tot > 0 else 0.0
            sp["coverage_by_service"] = sorted(
                [a for a in agg.values() if a["on_demand"] + a["covered"] > 0],
                key=lambda a: -(a["on_demand"] + a["covered"]))
        except Exception as exc:
            errors.append('sp_coverage: %s' % exc)
        try:
            r = self.ce.get_savings_plans_utilization(
                TimePeriod={'Start': start, 'End': end}, Granularity='MONTHLY')
            tot = r.get('Total', {})
            u = tot.get('Utilization', {})
            if float(u.get('TotalCommitment', 0) or 0) > 0:
                sp["utilization"] = {
                    "utilization_pct": float(u.get('UtilizationPercentage', 0)),
                    "total_commitment": float(u.get('TotalCommitment', 0)),
                    "used_commitment": float(u.get('UsedCommitment', 0)),
                    "unused_commitment": float(u.get('UnusedCommitment', 0)),
                    "net_savings": float((tot.get('Savings') or {}).get('NetSavings', 0))}
        except Exception as exc:
            if 'DataUnavailable' not in str(exc):
                errors.append('sp_utilization: %s' % exc)
        sp["window"] = {"start": start, "end": end}
        out["savings_plans"] = sp

        # Forecast detail: month-to-date, remaining, projected, bounds, 6-month history
        fc = {"history": [], "lower": None, "upper": None}
        try:
            months_back = (now.replace(day=1) - timedelta(days=170)).replace(day=1)
            for row in self._ue_ce_pages(
                    TimePeriod={'Start': months_back.strftime('%Y-%m-%d'), 'End': tomorrow},
                    Granularity='MONTHLY', Metrics=['UnblendedCost'], Filter=usage_f):
                fc["history"].append({
                    "month": row['TimePeriod']['Start'][:7],
                    "cost": float(row['Total']['UnblendedCost']['Amount']),
                    "partial": row['TimePeriod']['Start'][:7] == now.strftime('%Y-%m')})
        except Exception as exc:
            errors.append('forecast_history: %s' % exc)
        try:
            nxt = (now.replace(day=28) + timedelta(days=4)).replace(day=1)
            if now.strftime('%Y-%m-%d') < nxt.strftime('%Y-%m-%d'):
                r = self.ce.get_cost_forecast(
                    TimePeriod={'Start': now.strftime('%Y-%m-%d'), 'End': nxt.strftime('%Y-%m-%d')},
                    Granularity='MONTHLY', Metric='UNBLENDED_COST', Filter=usage_f,
                    PredictionIntervalLevel=80)
                res = (r.get('ForecastResultsByTime') or [{}])[0]
                if res.get('PredictionIntervalLowerBound') is not None:
                    fc["lower"] = float(res['PredictionIntervalLowerBound'])
                    fc["upper"] = float(res['PredictionIntervalUpperBound'])
        except Exception as exc:
            if 'DataUnavailable' not in str(exc):
                errors.append('forecast_bounds: %s' % exc)
        mtd = (base.get('current_month') or {}).get('total')
        rem = (base.get('forecast') or {}).get('total')
        fc.update(mtd=mtd, remaining=rem,
                  projected=(mtd + rem) if (mtd is not None and rem is not None) else None,
                  last_month=(base.get('last_month') or {}).get('total'))
        out["forecast"] = fc

        # Cost & Usage Reports and Data Exports
        try:
            cur = boto3.client('cur', region_name='us-east-1')
            for page in cur.get_paginator('describe_report_definitions').paginate():
                for d in page.get('ReportDefinitions', []):
                    out["cur"]["reports"].append({
                        "name": d.get('ReportName'), "time_unit": d.get('TimeUnit'),
                        "format": d.get('Format'), "compression": d.get('Compression'),
                        "bucket": d.get('S3Bucket'), "prefix": d.get('S3Prefix'),
                        "artifacts": d.get('AdditionalArtifacts', []),
                        "versioning": d.get('ReportVersioning')})
        except Exception as exc:
            errors.append('cur: %s' % exc)
        try:
            bcm = boto3.client('bcm-data-exports', region_name='us-east-1')
            token = None
            while True:
                kw = {'NextToken': token} if token else {}
                resp = bcm.list_exports(**kw)
                for e in resp.get('Exports', []):
                    st = e.get('ExportStatus') or {}
                    out["cur"]["exports"].append({
                        "name": e.get('ExportName'), "status": st.get('StatusCode'),
                        "last_refreshed": str(st.get('LastRefreshedAt', ''))[:19]})
                token = resp.get('NextToken')
                if not token:
                    break
        except Exception as exc:
            errors.append('data_exports: %s' % exc)
        return out

    # --- Model routing + RAG Optimisation (live data only) ---------------------
    _MR_PROFILE_PREFIXES = ('us.', 'eu.', 'apac.', 'global.', 'us-gov.', 'jp.', 'au.', 'ca.')

    @staticmethod
    def _arn_tail(arn):
        return (arn or '').split('/')[-1]

    def _get_ai_model_routing(self, now, ue):
        """Prompt routers, application inference profiles and the live per-model
        traffic mix (CloudWatch AWS/Bedrock + Cost Explorer) for the region."""
        errors = []
        out = {"has_data": False, "region": self.region, "routers": [],
               "app_profiles": [], "model_mix": [], "totals": {}, "errors": errors}
        br = boto3.client('bedrock', region_name=self.region)
        try:
            token = None
            while True:
                kw = {'maxResults': 100}
                if token:
                    kw['nextToken'] = token
                resp = br.list_prompt_routers(**kw)
                for r in resp.get('promptRouterSummaries', []):
                    out["routers"].append({
                        "name": r.get('promptRouterName'),
                        "type": r.get('type'),
                        "status": r.get('status'),
                        "models": [self._arn_tail(m.get('modelArn')) for m in r.get('models', [])],
                        "fallback_model": self._arn_tail((r.get('fallbackModel') or {}).get('modelArn')),
                        "quality_difference": (r.get('routingCriteria') or {}).get('responseQualityDifference'),
                    })
                token = resp.get('nextToken')
                if not token:
                    break
        except Exception as exc:
            errors.append('prompt_routers: %s' % exc)
        try:
            token = None
            while True:
                kw = {'typeEquals': 'APPLICATION', 'maxResults': 100}
                if token:
                    kw['nextToken'] = token
                resp = br.list_inference_profiles(**kw)
                for p in resp.get('inferenceProfileSummaries', []):
                    out["app_profiles"].append({
                        "name": p.get('inferenceProfileName'),
                        "status": p.get('status'),
                        "models": [self._arn_tail(m.get('modelArn')) for m in p.get('models', [])],
                    })
                token = resp.get('nextToken')
                if not token:
                    break
        except Exception as exc:
            errors.append('inference_profiles: %s' % exc)

        usage = (ue or {}).get('usage', {}) or {}
        cost = (ue or {}).get('cost', {}) or {}
        cost_by = {b['model_id']: b['cost'] for b in cost.get('by_model', [])}
        gen = [m for m in usage.get('models', [])
               if not any(k in m['model_id'].lower() for k in ('embed', 'rerank'))]
        total_inv = sum(m['invocations'] for m in gen)
        total_tok = sum(m['total_tokens'] for m in gen)
        for m in sorted(gen, key=lambda x: -x['invocations']):
            c = cost_by.get(m['model_id'])
            out["model_mix"].append({
                "model_id": m['model_id'],
                "access": ('Cross-region inference profile'
                           if m['model_id'].startswith(self._MR_PROFILE_PREFIXES) else 'Direct model ID'),
                "invocations": m['invocations'],
                "invocation_share": (m['invocations'] / total_inv * 100) if total_inv else None,
                "total_tokens": m['total_tokens'],
                "avg_tokens_per_invocation": (m['total_tokens'] / m['invocations']) if m['invocations'] else None,
                "cost": c,
                "cost_per_1k_invocations": (c / m['invocations'] * 1000) if (c is not None and m['invocations']) else None,
                "avg_latency_ms": m.get('avg_latency_ms'),
            })
        out["totals"] = {"invocations": total_inv, "tokens": total_tok,
                         "models": len(gen),
                         "cost": sum(r['cost'] for r in out["model_mix"] if r['cost'] is not None)}
        out["window"] = (ue or {}).get('window')
        out["has_data"] = bool(out["routers"] or out["app_profiles"] or out["model_mix"])
        return out

    # Cost Explorer SERVICE names that carry RAG infrastructure spend.
    _RAG_CE_SERVICES = ['Amazon OpenSearch Service', 'Amazon Kendra']

    def _get_ai_rag(self, now, ue):
        """Knowledge bases, vector stores, embedding usage and RAG-related spend."""
        errors = []
        out = {"has_data": False, "region": self.region, "knowledge_bases": [],
               "vector_collections": [], "kendra_indexes": [], "embedding_models": [],
               "embedding_cost": None, "service_costs": [], "errors": errors}
        # Bedrock Knowledge Bases
        try:
            ba = boto3.client('bedrock-agent', region_name=self.region)
            for page in ba.get_paginator('list_knowledge_bases').paginate():
                for kb in page.get('knowledgeBaseSummaries', []):
                    row = {"name": kb.get('name'), "status": kb.get('status'),
                           "updated_at": str(kb.get('updatedAt', ''))[:19],
                           "embedding_model": None, "vector_store": None, "data_sources": None}
                    try:
                        d = ba.get_knowledge_base(knowledgeBaseId=kb['knowledgeBaseId'])['knowledgeBase']
                        vkc = d.get('knowledgeBaseConfiguration', {}).get('vectorKnowledgeBaseConfiguration', {})
                        row["embedding_model"] = self._arn_tail(vkc.get('embeddingModelArn'))
                        row["vector_store"] = (d.get('storageConfiguration') or {}).get('type')
                        ds = ba.list_data_sources(knowledgeBaseId=kb['knowledgeBaseId'], maxResults=100)
                        row["data_sources"] = len(ds.get('dataSourceSummaries', []))
                    except Exception as exc:
                        errors.append('kb_detail: %s' % exc)
                    out["knowledge_bases"].append(row)
        except Exception as exc:
            errors.append('knowledge_bases: %s' % exc)
        # OpenSearch Serverless collections
        try:
            aoss = boto3.client('opensearchserverless', region_name=self.region)
            token = None
            while True:
                kw = {'maxResults': 100}
                if token:
                    kw['nextToken'] = token
                resp = aoss.list_collections(**kw)
                for c in resp.get('collectionSummaries', []):
                    out["vector_collections"].append({"name": c.get('name'), "status": c.get('status')})
                token = resp.get('nextToken')
                if not token:
                    break
            if out["vector_collections"]:
                names = [c['name'] for c in out["vector_collections"]]
                detail = aoss.batch_get_collection(names=names[:100]).get('collectionDetails', [])
                types = {d['name']: d.get('type') for d in detail}
                for c in out["vector_collections"]:
                    c["type"] = types.get(c['name'])
        except Exception as exc:
            errors.append('opensearch_serverless: %s' % exc)
        # Kendra indexes
        try:
            kd = boto3.client('kendra', region_name=self.region)
            resp = kd.list_indices(MaxResults=100)
            for i in resp.get('IndexConfigurationSummaryItems', []):
                out["kendra_indexes"].append({"name": i.get('Name'), "edition": i.get('Edition'),
                                              "status": i.get('Status')})
        except Exception as exc:
            errors.append('kendra: %s' % exc)
        # Embedding model usage (live CloudWatch) and cost (Cost Explorer usage types)
        usage = (ue or {}).get('usage', {}) or {}
        cost = (ue or {}).get('cost', {}) or {}
        for m in usage.get('models', []):
            if 'embed' in m['model_id'].lower():
                out["embedding_models"].append({
                    "model_id": m['model_id'], "invocations": m['invocations'],
                    "input_tokens": m['input_tokens'],
                    "avg_latency_ms": m.get('avg_latency_ms')})
        emb_rows = [r for r in cost.get('usage_types', []) if 'embed' in r['usage_type'].lower()]
        if emb_rows:
            out["embedding_cost"] = sum(r['cost'] for r in emb_rows)
        # RAG infrastructure spend by service (gross usage, last 30 days)
        try:
            start, end = self._ue_window(now)
            totals = {}
            for row in self._ue_ce_pages(
                    TimePeriod={'Start': start.strftime('%Y-%m-%d'), 'End': end.strftime('%Y-%m-%d')},
                    Granularity='MONTHLY', Metrics=['UnblendedCost'],
                    Filter={'And': [self._usage_filter(),
                                    {'Dimensions': {'Key': 'REGION', 'Values': [self.region]}},
                                    {'Dimensions': {'Key': 'SERVICE', 'Values': self._RAG_CE_SERVICES}}]},
                    GroupBy=[{'Type': 'DIMENSION', 'Key': 'SERVICE'}]):
                for g in row.get('Groups', []):
                    totals[g['Keys'][0]] = totals.get(g['Keys'][0], 0.0) + float(
                        g['Metrics']['UnblendedCost']['Amount'])
            out["service_costs"] = [{"service": s, "cost": c} for s, c in sorted(totals.items()) if c > 0]
            out["window"] = {"start": start.strftime('%Y-%m-%d'), "end": end.strftime('%Y-%m-%d'),
                             "days": UE_WINDOW_DAYS}
        except Exception as exc:
            errors.append('rag_cost: %s' % exc)
        out["has_data"] = bool(out["knowledge_bases"] or out["vector_collections"] or
                               out["kendra_indexes"] or out["embedding_models"] or
                               out["service_costs"])
        return out

    def _get_tech_debt(self, now):
        """Orchestrate the tech-debt & licensing snapshot across 8 service
        categories plus Licensing.

        Each category helper owns its own try/except and returns a
        {'has_data': bool, ...} structure so a denied/absent service never
        throws. The storage helper computes the EBS-unencrypted count once and
        shares it with the security helper to avoid a duplicate describe call.
        """
        storage, ebs_unencrypted = self._get_td_storage()
        categories = {
            "compute": self._get_td_compute(),
            "storage": storage,
            "database": self._get_td_database(),
            "containers": self._get_td_containers(),
            "network": self._get_td_network(),
            "security": self._get_td_security(ebs_unencrypted),
            "identity": self._get_td_identity(),
            "compliance": self._get_td_compliance(),
        }
        # Strict tech-debt view: the detail table must list ONLY resources that
        # actually carry debt. Resources with a clean status are dropped from
        # items[]; a category whose items become empty flips has_data to False
        # so the tab renders "There are not enough data to report" instead of a
        # misleading clean roster. Summary counts and charts are left intact so
        # the KPI cards / charts still show the full inventory picture.
        self._filter_td_to_debt_only(categories)
        return {
            "provider": "aws",
            "categories": categories,
            "licensing": self._get_td_licensing(now),
        }

    # Issue strings that mean "no tech debt" (item is a clean/inventory row).
    _TD_CLEAN_ISSUES = {
        "current-gen, no action", "supported runtime", "container image",
        "no issues", "current", "inventory", "associated", "none", "ok", "",
    }

    @classmethod
    def _filter_td_to_debt_only(cls, categories):
        """Mutate each category in place so items[] holds ONLY flagged (debt)
        resources, then recompute has_data. Keeps summary/chart untouched."""
        for key, cat in categories.items():
            if not isinstance(cat, dict):
                continue
            items = cat.get("items") or []
            if not items:
                # Nothing listed: a clean inventory is not tech debt.
                cat["has_data"] = False
                continue
            if key == "identity":
                flagged = [
                    it for it in items
                    if str(it.get("mfa", "")).lower() == "no"
                    or (it.get("stale_keys") or 0)
                ]
            else:
                flagged = [
                    it for it in items
                    if str(it.get("issue", "")).strip().lower() not in cls._TD_CLEAN_ISSUES
                ]
            cat["items"] = flagged
            cat["has_data"] = len(flagged) > 0

    @staticmethod
    def _td_empty_category():
        """Zero/empty category structure used on any error or absence."""
        return {
            "has_data": False,
            "summary": [],
            "items": [],
            "chart": {"labels": [], "values": []},
        }

    def _get_td_compute(self):
        """EC2 previous-gen families + deprecated Lambda runtimes (live)."""
        cat = self._td_empty_category()
        try:
            ec2 = boto3.client('ec2', region_name=self.region)
            lam = boto3.client('lambda', region_name=self.region)

            total_instances = 0
            prev_gen = 0
            items = []
            paginator = ec2.get_paginator('describe_instances')
            for page in paginator.paginate():
                for reservation in page.get('Reservations', []):
                    for inst in reservation.get('Instances', []):
                        total_instances += 1
                        itype = inst.get('InstanceType', '')
                        family = itype.split('.')[0] if '.' in itype else itype
                        state = inst.get('State', {}).get('Name', '')
                        az = inst.get('Placement', {}).get('AvailabilityZone', '')
                        is_prev_gen = family in PREVIOUS_GEN_EC2_FAMILIES
                        if is_prev_gen:
                            prev_gen += 1
                        detail_bits = [b for b in (itype, state, az) if b]
                        items.append({
                            "resource_id": inst.get('InstanceId', ''),
                            "type": "EC2 instance",
                            "detail": " \u00b7 ".join(detail_bits),
                            "state": state,
                            "issue": ("Previous-generation instance family"
                                      if is_prev_gen else "Current-gen, no action"),
                        })

            total_functions = 0
            deprecated_runtimes = 0
            fn_paginator = lam.get_paginator('list_functions')
            for page in fn_paginator.paginate():
                for fn in page.get('Functions', []):
                    total_functions += 1
                    runtime = fn.get('Runtime')
                    memory = fn.get('MemorySize')
                    # Container-image functions have no Runtime.
                    if runtime:
                        detail = runtime
                        if memory:
                            detail = "{0} \u00b7 {1}MB".format(runtime, memory)
                        is_deprecated = runtime not in SUPPORTED_LAMBDA_RUNTIMES
                        issue = ("Deprecated / unsupported runtime"
                                 if is_deprecated else "Supported runtime")
                    else:
                        detail = "container image"
                        if memory:
                            detail = "container image \u00b7 {0}MB".format(memory)
                        is_deprecated = False
                        issue = "Container image"
                    if is_deprecated:
                        deprecated_runtimes += 1
                    items.append({
                        "resource_id": fn.get('FunctionName', ''),
                        "type": "Lambda function",
                        "detail": detail,
                        "state": "",
                        "issue": issue,
                    })

            has_data = total_instances > 0 or total_functions > 0
            cat = {
                "has_data": has_data,
                "summary": [
                    {"label": "EC2 instances", "value": total_instances},
                    {"label": "Previous-gen instances", "value": prev_gen},
                    {"label": "Lambda functions", "value": total_functions},
                    {"label": "Deprecated runtimes", "value": deprecated_runtimes},
                ],
                "items": items,
                "chart": {
                    "labels": ["Current-gen EC2", "Previous-gen EC2",
                               "Supported runtimes", "Deprecated runtimes"],
                    "values": [max(total_instances - prev_gen, 0), prev_gen,
                               max(total_functions - deprecated_runtimes, 0),
                               deprecated_runtimes],
                },
            }
        except Exception:
            return self._td_empty_category()
        return cat

    def _get_td_storage(self):
        """EBS volume + snapshot hygiene (live).

        Returns a (category_dict, ebs_unencrypted_count) tuple so the security
        helper can reuse the unencrypted count without a second describe call.
        """
        try:
            ec2 = boto3.client('ec2', region_name=self.region)

            total_volumes = 0
            unencrypted = 0
            gp2_legacy = 0
            unattached = 0
            items = []
            vol_paginator = ec2.get_paginator('describe_volumes')
            for page in vol_paginator.paginate():
                for vol in page.get('Volumes', []):
                    total_volumes += 1
                    vol_encrypted = vol.get('Encrypted')
                    vol_type = vol.get('VolumeType', '')
                    vol_state = vol.get('State', '')
                    reasons = []
                    if vol_encrypted is False:
                        unencrypted += 1
                        reasons.append("Unencrypted")
                    if vol_type == 'gp2':
                        gp2_legacy += 1
                        reasons.append("Legacy gp2 \u2014 consider gp3")
                    if vol_state == 'available':
                        unattached += 1
                        reasons.append("Unattached/orphaned")
                    attachments = vol.get('Attachments', [])
                    attachment = (attachments[0].get('InstanceId', '')
                                  if attachments else '')
                    if not attachment:
                        attachment = "unattached"
                    size = vol.get('Size')
                    items.append({
                        "resource_id": vol.get('VolumeId', ''),
                        "type": "EBS volume",
                        "size": "{0} GiB".format(size) if size is not None else "",
                        "volume_type": vol_type,
                        "encrypted": "No" if vol_encrypted is False else "Yes",
                        "state": vol_state,
                        "attachment": attachment,
                        "issue": ", ".join(reasons) if reasons else "No issues",
                    })

            stale_snapshots = 0
            cutoff = datetime.utcnow() - timedelta(days=STALE_SNAPSHOT_DAYS)
            snap_paginator = ec2.get_paginator('describe_snapshots')
            for page in snap_paginator.paginate(OwnerIds=['self']):
                for snap in page.get('Snapshots', []):
                    start = snap.get('StartTime')
                    if start is not None:
                        # StartTime is tz-aware; compare naively on UTC.
                        start_naive = start.replace(tzinfo=None)
                        if start_naive < cutoff:
                            stale_snapshots += 1

            cat = {
                "has_data": total_volumes > 0,
                "summary": [
                    {"label": "EBS volumes", "value": total_volumes},
                    {"label": "Unencrypted", "value": unencrypted},
                    {"label": "Legacy gp2", "value": gp2_legacy},
                    {"label": "Unattached", "value": unattached},
                    {"label": "Stale snapshots", "value": stale_snapshots},
                ],
                "items": items,
                "chart": {
                    "labels": ["Unencrypted", "Legacy gp2", "Unattached",
                               "Stale snapshots"],
                    "values": [unencrypted, gp2_legacy, unattached, stale_snapshots],
                },
            }
            return cat, unencrypted
        except Exception:
            return self._td_empty_category(), 0

    def _get_td_database(self):
        """RDS engine/version currency (live)."""
        cat = self._td_empty_category()
        try:
            rds = boto3.client('rds', region_name=self.region)
            total = 0
            old_major = 0
            items = []
            paginator = rds.get_paginator('describe_db_instances')
            for page in paginator.paginate():
                for db in page.get('DBInstances', []):
                    total += 1
                    engine = db.get('Engine', '')
                    version = db.get('EngineVersion', '')
                    major = 0
                    if version:
                        try:
                            major = int(str(version).split('.')[0])
                        except (ValueError, TypeError):
                            major = 0
                    threshold = OLD_RDS_ENGINE_MAJORS.get(engine)
                    is_old = threshold is not None and major < threshold
                    if is_old:
                        old_major += 1
                    items.append({
                        "resource_id": db.get('DBInstanceIdentifier', ''),
                        "engine": engine,
                        "version": version,
                        "issue": "Old engine major" if is_old else "Current",
                    })
            cat = {
                "has_data": total > 0,
                "summary": [
                    {"label": "RDS instances", "value": total},
                    {"label": "Old engine major", "value": old_major},
                ],
                "items": items,
                "chart": {
                    "labels": ["Current engine", "Old engine major"],
                    "values": [max(total - old_major, 0), old_major],
                },
            }
        except Exception:
            return self._td_empty_category()
        return cat

    def _get_td_containers(self):
        """EKS version currency + ECS cluster inventory (live)."""
        cat = self._td_empty_category()
        try:
            eks = boto3.client('eks', region_name=self.region)
            ecs = boto3.client('ecs', region_name=self.region)

            eks_clusters = 0
            eks_outdated = 0
            items = []
            cluster_names = []
            eks_paginator = eks.get_paginator('list_clusters')
            for page in eks_paginator.paginate():
                cluster_names.extend(page.get('clusters', []))
            for name in cluster_names:
                eks_clusters += 1
                desc = eks.describe_cluster(name=name)
                version = desc.get('cluster', {}).get('version', '')
                outdated = bool(version) and version < LATEST_EKS_VERSION
                if outdated:
                    eks_outdated += 1
                items.append({
                    "resource_id": name,
                    "type": "EKS cluster",
                    "detail": "v{0}".format(version) if version else "unknown",
                    "issue": "Behind latest ({0})".format(LATEST_EKS_VERSION) if outdated else "Current",
                })

            ecs_clusters = 0
            ecs_paginator = ecs.get_paginator('list_clusters')
            for page in ecs_paginator.paginate():
                arns = page.get('clusterArns', [])
                ecs_clusters += len(arns)
                for arn in arns:
                    items.append({
                        "resource_id": arn.split('/')[-1],
                        "type": "ECS cluster",
                        "detail": "",
                        "issue": "Inventory",
                    })

            has_data = eks_clusters > 0 or ecs_clusters > 0
            cat = {
                "has_data": has_data,
                "summary": [
                    {"label": "EKS clusters", "value": eks_clusters},
                    {"label": "EKS behind latest", "value": eks_outdated},
                    {"label": "ECS clusters", "value": ecs_clusters},
                ],
                "items": items,
                "chart": {
                    "labels": ["EKS current", "EKS outdated", "ECS clusters"],
                    "values": [max(eks_clusters - eks_outdated, 0), eks_outdated,
                               ecs_clusters],
                },
            }
            if not has_data:
                return self._td_empty_category()
        except Exception:
            return self._td_empty_category()
        return cat

    def _get_td_network(self):
        """Unattached EIPs + default-VPC usage (live)."""
        cat = self._td_empty_category()
        try:
            ec2 = boto3.client('ec2', region_name=self.region)

            items = []

            addrs = ec2.describe_addresses()
            total_eips = 0
            unattached_eips = 0
            for addr in addrs.get('Addresses', []):
                total_eips += 1
                association_id = addr.get('AssociationId')
                public_ip = addr.get('PublicIp', '')
                instance_id = addr.get('InstanceId', '')
                if not association_id:
                    unattached_eips += 1
                    detail = public_ip
                    issue = "Unassociated EIP (billed)"
                else:
                    detail = public_ip
                    if instance_id:
                        detail = "{0} \u2192 {1}".format(public_ip, instance_id)
                    issue = "Associated"
                items.append({
                    "resource_id": addr.get('AllocationId', '') or public_ip,
                    "type": "Elastic IP",
                    "detail": detail,
                    "issue": issue,
                })

            # Security groups open to the internet (read-only scan; reuses the
            # already-granted ec2:DescribeSecurityGroups permission).
            open_sgs = 0
            try:
                sg_paginator = ec2.get_paginator('describe_security_groups')
                for page in sg_paginator.paginate():
                    for sg in page.get('SecurityGroups', []):
                        ports = []
                        for rule in sg.get('IpPermissions', []):
                            open_to_world = any(
                                r.get('CidrIp') == '0.0.0.0/0'
                                for r in rule.get('IpRanges', []))
                            if not open_to_world:
                                continue
                            proto = rule.get('IpProtocol', '')
                            if proto == '-1':
                                ports.append('all')
                            else:
                                from_p = rule.get('FromPort')
                                to_p = rule.get('ToPort')
                                if from_p is None and to_p is None:
                                    ports.append(proto or 'all')
                                elif from_p == to_p:
                                    ports.append(str(from_p))
                                else:
                                    ports.append("{0}-{1}".format(from_p, to_p))
                        if ports:
                            open_sgs += 1
                            items.append({
                                "resource_id": sg.get('GroupId', ''),
                                "type": "Security group",
                                "detail": "open ports: {0}".format(
                                    ", ".join(ports)),
                                "issue": "Open to the internet (0.0.0.0/0)",
                            })
            except Exception:
                open_sgs = 0

            vpcs = ec2.describe_vpcs()
            total_vpcs = 0
            default_vpcs = 0
            for vpc in vpcs.get('Vpcs', []):
                total_vpcs += 1
                if vpc.get('IsDefault'):
                    default_vpcs += 1
                    items.append({
                        "resource_id": vpc.get('VpcId', ''),
                        "type": "VPC",
                        "detail": vpc.get('CidrBlock', ''),
                        "issue": "Default VPC in use",
                    })

            cat = {
                "has_data": True,
                "summary": [
                    {"label": "Elastic IPs", "value": total_eips},
                    {"label": "Unattached EIPs", "value": unattached_eips},
                    {"label": "VPCs", "value": total_vpcs},
                    {"label": "Default VPCs", "value": default_vpcs},
                ],
                "items": items,
                "chart": {
                    "labels": ["Attached EIPs", "Unattached EIPs",
                               "Custom VPCs", "Default VPCs"],
                    "values": [max(total_eips - unattached_eips, 0), unattached_eips,
                               max(total_vpcs - default_vpcs, 0), default_vpcs],
                },
            }
        except Exception:
            return self._td_empty_category()
        return cat

    def _get_td_security(self, ebs_unencrypted):
        """Open security groups + SecurityHub probe; reuses EBS-unencrypted
        count computed by the storage helper."""
        cat = self._td_empty_category()
        try:
            ec2 = boto3.client('ec2', region_name=self.region)

            total_sgs = 0
            open_ingress_sgs = 0
            items = []
            sg_paginator = ec2.get_paginator('describe_security_groups')
            for page in sg_paginator.paginate():
                for sg in page.get('SecurityGroups', []):
                    total_sgs += 1
                    is_open = False
                    for rule in sg.get('IpPermissions', []):
                        for ip_range in rule.get('IpRanges', []):
                            if ip_range.get('CidrIp') == '0.0.0.0/0':
                                is_open = True
                    if is_open:
                        open_ingress_sgs += 1
                        items.append({
                            "resource_id": sg.get('GroupId', ''),
                            "type": "Security group",
                            "issue": "Ingress open to 0.0.0.0/0",
                        })

            # SecurityHub enablement probe (guarded): a denied/invalid-access
            # response just means SecurityHub is not enabled/accessible.
            securityhub_enabled = False
            try:
                sh = boto3.client('securityhub', region_name=self.region)
                sh.get_findings(MaxResults=1)
                securityhub_enabled = True
            except Exception:
                securityhub_enabled = False

            if ebs_unencrypted:
                items.append({"resource_id": "", "type": "EBS",
                              "issue": "Unencrypted volumes: {0}".format(ebs_unencrypted)})

            cat = {
                "has_data": True,
                "summary": [
                    {"label": "Security groups", "value": total_sgs},
                    {"label": "Open to 0.0.0.0/0", "value": open_ingress_sgs},
                    {"label": "Unencrypted EBS", "value": ebs_unencrypted},
                    {"label": "SecurityHub",
                     "value": "Enabled" if securityhub_enabled else "Not enabled"},
                ],
                "items": items,
                "chart": {
                    "labels": ["Restricted SGs", "Open SGs", "Unencrypted EBS"],
                    "values": [max(total_sgs - open_ingress_sgs, 0),
                               open_ingress_sgs, ebs_unencrypted],
                },
            }
        except Exception:
            return self._td_empty_category()
        return cat

    def _get_td_identity(self):
        """IAM users: MFA, stale access keys, attached policies (live)."""
        cat = self._td_empty_category()
        try:
            iam = boto3.client('iam', region_name=self.region)

            total_users = 0
            no_mfa = 0
            stale_keys = 0
            items = []
            cutoff = datetime.utcnow() - timedelta(days=STALE_ACCESS_KEY_DAYS)

            user_paginator = iam.get_paginator('list_users')
            for page in user_paginator.paginate():
                for user in page.get('Users', []):
                    total_users += 1
                    user_name = user.get('UserName', '')

                    mfa = iam.list_mfa_devices(UserName=user_name)
                    has_mfa = bool(mfa.get('MFADevices'))
                    if not has_mfa:
                        no_mfa += 1

                    user_stale_keys = 0
                    keys = iam.list_access_keys(UserName=user_name)
                    for key in keys.get('AccessKeyMetadata', []):
                        key_id = key.get('AccessKeyId', '')
                        last_used = iam.get_access_key_last_used(AccessKeyId=key_id)
                        used_date = last_used.get('AccessKeyLastUsed', {}).get('LastUsedDate')
                        reference = used_date or key.get('CreateDate')
                        if reference is not None:
                            ref_naive = reference.replace(tzinfo=None)
                            if ref_naive < cutoff:
                                user_stale_keys += 1
                    stale_keys += user_stale_keys

                    attached = iam.list_attached_user_policies(UserName=user_name)
                    attached_count = len(attached.get('AttachedPolicies', []))

                    items.append({
                        "resource_id": user_name,
                        "mfa": "Yes" if has_mfa else "No",
                        "stale_keys": user_stale_keys,
                        "attached_policies": attached_count,
                    })

            cat = {
                "has_data": total_users > 0,
                "summary": [
                    {"label": "IAM users", "value": total_users},
                    {"label": "Without MFA", "value": no_mfa},
                    {"label": "Stale access keys", "value": stale_keys},
                ],
                "items": items,
                "chart": {
                    "labels": ["With MFA", "Without MFA"],
                    "values": [max(total_users - no_mfa, 0), no_mfa],
                },
            }
        except Exception:
            return self._td_empty_category()
        return cat

    def _get_td_compliance(self):
        """AWS Config rule compliance (live)."""
        cat = self._td_empty_category()
        try:
            config = boto3.client('config', region_name=self.region)

            total_rules = 0
            rules_paginator = config.get_paginator('describe_config_rules')
            for page in rules_paginator.paginate():
                total_rules += len(page.get('ConfigRules', []))

            if total_rules == 0:
                return self._td_empty_category()

            noncompliant = 0
            items = []
            comp = config.describe_compliance_by_config_rule()
            for rule in comp.get('ComplianceByConfigRules', []):
                compliance = rule.get('Compliance', {}).get('ComplianceType', '')
                if compliance == 'NON_COMPLIANT':
                    noncompliant += 1
                    items.append({
                        "resource_id": rule.get('ConfigRuleName', ''),
                        "issue": "Non-compliant",
                    })

            cat = {
                "has_data": True,
                "summary": [
                    {"label": "Config rules", "value": total_rules},
                    {"label": "Non-compliant", "value": noncompliant},
                ],
                "items": items,
                "chart": {
                    "labels": ["Compliant", "Non-compliant"],
                    "values": [max(total_rules - noncompliant, 0), noncompliant],
                },
            }
        except Exception:
            return self._td_empty_category()
        return cat

    def _get_td_licensing(self, now):
        """License Manager configs + CE purchase-type mix (live).

        purchase_mix comes from Cost Explorer grouped by PURCHASE_TYPE for the
        current month and is populated even when License Manager is denied.
        """
        result = {
            "has_data": False,
            "purchase_mix": [],
            "license_configs": [],
            "note": "",
        }
        try:
            # License Manager (guarded independently).
            try:
                lm = boto3.client('license-manager', region_name=self.region)
                lm_resp = lm.list_license_configurations()
                for lc in lm_resp.get('LicenseConfigurations', []):
                    result["license_configs"].append({
                        "name": lc.get('Name', ''),
                        "type": lc.get('LicenseCountingType', ''),
                        "count": lc.get('LicenseCount', 0),
                    })
            except Exception:
                result["note"] = ("License Manager not accessible; showing "
                                  "purchase-type mix from Cost Explorer only.")

            # Cost Explorer purchase-type mix for the current month.
            try:
                start = now.replace(day=1).strftime('%Y-%m-%d')
                end = now.strftime('%Y-%m-%d')
                if start == end:
                    end = (now + timedelta(days=1)).strftime('%Y-%m-%d')
                r = self.ce.get_cost_and_usage(
                    TimePeriod={'Start': start, 'End': end},
                    Granularity='MONTHLY',
                    Metrics=['UnblendedCost'],
                    GroupBy=[{'Type': 'DIMENSION', 'Key': 'PURCHASE_TYPE'}]
                )
                for res in r.get('ResultsByTime', []):
                    for group in res.get('Groups', []):
                        cost = float(group['Metrics']['UnblendedCost']['Amount'])
                        if cost > 0.001:
                            result["purchase_mix"].append({
                                "type": group['Keys'][0],
                                "cost": round(cost, 2),
                            })
                result["purchase_mix"].sort(key=lambda x: x['cost'], reverse=True)
            except Exception:
                pass

            result["has_data"] = bool(result["purchase_mix"]) or bool(result["license_configs"])
        except Exception:
            return {"has_data": False, "purchase_mix": [], "license_configs": [], "note": ""}
        return result
