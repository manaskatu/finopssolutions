"""
AWS Cost Optimization Dashboard
Multi-tab dashboard covering the full FinOps architecture:
- Cost Overview (spend summary, trends, forecasts)
- Optimization (rightsizing, idle resources, savings plans)
- Anomalies (cost anomaly detection findings)
- Governance (budgets, tags, allocation)
"""
from flask import Flask, render_template, jsonify, request, redirect
import json
import os
from datetime import datetime

app = Flask(__name__)

# Import collectors
from collector import CostCollector

collector = CostCollector()
import storage

DATA_DIR = os.path.join(os.path.dirname(__file__), 'data')
if not storage.is_s3():          # serverless keeps data in S3; the code dir is read-only
    os.makedirs(DATA_DIR, exist_ok=True)

# Cognito sign-in (serverless deployment). Off unless AUTH_MODE=cognito, so the
# EC2 deployment and the unit tests behave exactly as before.
import auth
auth.init_app(app)

DEFAULT_REGION = os.environ.get('DASHBOARD_DEFAULT_REGION') or 'us-east-1'

# Multi-cloud provider dimension. The AWS path (provider omitted or 'aws') must
# behave byte-for-byte as before; the provider dimension threads through the
# same way ?region= does.
SUPPORTED_PROVIDERS = ('aws', 'azure', 'gcp', 'oci')
DEFAULT_PROVIDER = 'aws'
DEFAULT_REGION_BY_PROVIDER = {'aws': DEFAULT_REGION, 'azure': 'eastus'}

# Region List-of-Values per provider. The AWS list is transcribed byte-for-byte
# from the templates/dashboard.html region <select> (same codes, display
# strings and order). GCP/OCI are intentionally absent (work-in-progress).
PROVIDER_REGIONS = {
    'aws': [
        {'code': 'us-east-1', 'name': 'US East (N. Virginia)'},
        {'code': 'us-east-2', 'name': 'US East (Ohio)'},
        {'code': 'us-west-1', 'name': 'US West (N. California)'},
        {'code': 'us-west-2', 'name': 'US West (Oregon)'},
        {'code': 'eu-west-1', 'name': 'Europe (Ireland)'},
        {'code': 'eu-west-2', 'name': 'Europe (London)'},
        {'code': 'eu-central-1', 'name': 'Europe (Frankfurt)'},
        {'code': 'ap-southeast-1', 'name': 'Asia Pacific (Singapore)'},
        {'code': 'ap-southeast-2', 'name': 'Asia Pacific (Sydney)'},
        {'code': 'ap-northeast-1', 'name': 'Asia Pacific (Tokyo)'},
        {'code': 'ca-central-1', 'name': 'Canada (Central)'},
        {'code': 'sa-east-1', 'name': 'South America (Sao Paulo)'},
    ],
    'azure': [
        {'code': 'eastus', 'name': 'East US'},
        {'code': 'eastus2', 'name': 'East US 2'},
        {'code': 'westus', 'name': 'West US'},
        {'code': 'westus2', 'name': 'West US 2'},
        {'code': 'centralus', 'name': 'Central US'},
        {'code': 'westeurope', 'name': 'West Europe'},
        {'code': 'northeurope', 'name': 'North Europe'},
        {'code': 'uksouth', 'name': 'UK South'},
        {'code': 'southeastasia', 'name': 'Southeast Asia'},
        {'code': 'australiaeast', 'name': 'Australia East'},
    ],
}
PROVIDER_REGIONS_JSON = json.dumps(PROVIDER_REGIONS)

# Lazily-instantiated Azure collector. The import of azure_collector (which
# pulls in requests) happens only on the first Azure request, so an AWS request
# never imports the Azure code path and an import error there can never break
# AWS pages.
_azure_collector = None


def _get_azure_collector():
    """Return a lazily-imported, cached AzureCostCollector instance."""
    global _azure_collector
    if _azure_collector is None:
        from azure_collector import AzureCostCollector
        _azure_collector = AzureCostCollector()
    return _azure_collector


def collect_for(provider, region):
    """Collect a fresh snapshot for the given provider/region."""
    if provider == 'azure':
        return _get_azure_collector().collect_all(region)
    return collector.collect_all(region)


def snapshot_file_for(provider, region):
    """Resolve the snapshot file path for a provider/region.

    For AWS (provider omitted or 'aws') the filename is EXACTLY
    cost_snapshot_<region>.json, unchanged from before.
    """
    if provider == 'azure':
        return os.path.join(DATA_DIR, f'cost_snapshot_azure_{region}.json')
    return os.path.join(DATA_DIR, f'cost_snapshot_{region}.json')


def get_snapshot_file(region, provider=None):
    """Get the snapshot file path for a specific region/provider."""
    return snapshot_file_for(provider or DEFAULT_PROVIDER, region)


def load_snapshot(region=None, provider=None):
    """Load cached cost snapshot for a region/provider."""
    provider = provider or DEFAULT_PROVIDER
    if not region:
        region = DEFAULT_REGION_BY_PROVIDER.get(provider, DEFAULT_REGION)
    filepath = get_snapshot_file(region, provider)
    return storage.read_json(DATA_DIR, os.path.basename(filepath), None)


def save_snapshot(data, region=None, provider=None):
    """Save cost snapshot for a region/provider."""
    provider = provider or DEFAULT_PROVIDER
    if not region:
        region = data.get('region', DEFAULT_REGION_BY_PROVIDER.get(provider, DEFAULT_REGION))
    filepath = get_snapshot_file(region, provider)
    storage.write_json(DATA_DIR, os.path.basename(filepath), data)


def get_current_provider():
    """Get provider from query parameter, coercing unknown/missing to default."""
    p = request.args.get('provider', DEFAULT_PROVIDER)
    return p if p in SUPPORTED_PROVIDERS else DEFAULT_PROVIDER


def get_current_region(provider=None):
    """Get region from query parameter or the provider's default."""
    provider = provider or get_current_provider()
    default = DEFAULT_REGION_BY_PROVIDER.get(provider, DEFAULT_REGION)
    return request.args.get('region', default)


def render_dashboard(tab, subtab=None):
    """Render the dashboard shell for a tab with the provider dimension threaded."""
    provider = get_current_provider()
    region = get_current_region(provider)
    data = load_snapshot(region, provider)
    return render_template(
        'dashboard.html',
        tab=tab,
        data=data,
        current_region=region,
        current_provider=provider,
        provider_regions=PROVIDER_REGIONS,
        provider_regions_json=PROVIDER_REGIONS_JSON,
        subtab=subtab,
    )


@app.route('/')
def overview():
    """Cost Overview tab."""
    return render_dashboard('overview')


@app.route('/optimization')
def optimization():
    """Optimization Recommendations tab."""
    return render_dashboard('optimization')


@app.route('/anomalies')
def anomalies():
    """Cost Anomalies tab."""
    return render_dashboard('anomalies')


@app.route('/governance')
def governance():
    """Governance & Budgets tab."""
    return render_dashboard('governance')


@app.route('/recommendations')
def recommendations():
    """Recommendations tab."""
    return render_dashboard('recommendations')


@app.route('/remediation')
def remediation():
    """Remediation tab with CLI commands."""
    return render_dashboard('remediation')


@app.route('/api/remediation')
def api_remediation():
    """AWS Remediation tab data: listed recommendations + agent-written runbooks."""
    import remediation_engine
    region = request.args.get('region') or DEFAULT_REGION
    try:
        return jsonify(remediation_engine.build_view(region, DATA_DIR))
    except ValueError as e:
        return jsonify({"status": "error", "message": str(e)}), 400


@app.route('/api/remediation/generate', methods=['POST'])
def api_remediation_generate():
    """Ask the AgentCore remediation agent (Amazon Nova Pro) to write runbooks."""
    import remediation_engine
    body = request.get_json(silent=True) or {}
    region = body.get('region') or DEFAULT_REGION
    keys = body.get('keys') if isinstance(body.get('keys'), list) else None
    try:
        started, reason = remediation_engine.start_generation(
            region, DATA_DIR, force=bool(body.get('force')), only_keys=keys)
    except ValueError as e:
        return jsonify({"status": "error", "message": str(e)}), 400
    return jsonify({"status": "started" if started else "busy", "message": reason}), (202 if started else 409)


@app.route('/tagging')
def tagging():
    """Tagging compliance tab."""
    return render_dashboard('tagging')


@app.route('/finopsforai')
def finopsforai():
    """FinOps for AI tab - AI/ML service cost tracking.

    Supports sub-tabs via the 'subtab' query parameter:
      - unit-economics (default for AWS): AI Unit Economics
      - overview (default for Azure): AI/ML service cost tracking
      - llm-analyzer: LLM Model Impact Analyzer
      - guardrails: AI Optimization Database & Guardrails
    """
    # Default landing sub-tab: "AI Unit Economics" for AWS. Azure has no such
    # sub-tab, so it keeps landing on the AI/ML cost overview. An explicit
    # ?subtab= value (including subtab=overview) is always honored.
    default_subtab = 'overview' if get_current_provider() == 'azure' else 'unit-economics'
    return render_dashboard('finopsforai', subtab=request.args.get('subtab', default_subtab))


@app.route('/container-cost-optimization')
def container_cost_optimization():
    """Container Cost Optimization tab - OpenCost-based Kubernetes cost allocation."""
    return render_dashboard('container-cost-optimization')


@app.route('/carbon-energy-optimization')
def carbon_energy_optimization():
    """Carbon and energy optimization tab (AWS only), populated by the
    'Carbon Emissions' Amazon Bedrock AgentCore agent."""
    return render_dashboard('carbon-energy-optimization')


@app.route('/tech-debt-licensing')
def tech_debt_licensing():
    """Tech Debt and Licensing tab."""
    return render_dashboard('tech-debt-licensing')


@app.route('/health')
def health():
    """Health check endpoint."""
    return jsonify({"status": "healthy"})


@app.route('/api/snapshot')
def api_snapshot():
    """Return full cost snapshot as JSON."""
    provider = get_current_provider()
    region = request.args.get('region') or DEFAULT_REGION_BY_PROVIDER.get(provider, DEFAULT_REGION)
    snapshot = load_snapshot(region, provider)
    return jsonify(snapshot or {})


@app.route('/api/refresh', methods=['POST'])
def api_refresh():
    """Trigger a fresh cost data collection."""
    try:
        body = request.json or {}
        provider = body.get('provider', DEFAULT_PROVIDER)
        if provider not in SUPPORTED_PROVIDERS:
            provider = DEFAULT_PROVIDER
        region = body.get('region') or DEFAULT_REGION_BY_PROVIDER.get(provider, DEFAULT_REGION)
        data = collect_for(provider, region)
        save_snapshot(data, region, provider)
        return jsonify({
            "status": "success",
            "provider": provider,
            "region": region,
            "collected_at": data.get("collected_at"),
            "total_mtd": data.get("current_month", {}).get("total", 0),
            "services_count": len(data.get("cost_by_service", [])),
            "recommendations_count": len(data.get("optimization", {}).get("recommendations", []))
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5000, debug=True)
