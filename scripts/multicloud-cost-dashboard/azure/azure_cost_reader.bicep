// azure_cost_reader.bicep
// ----------------------------------------------------------------------------
// Declarative alternative to azure_setup.sh / azure_setup.ps1 for operators who
// prefer Bicep over the imperative SP-creation script.
//
// It assigns the built-in "Cost Management Reader" role at SUBSCRIPTION scope to
// an ALREADY-EXISTING principal (service principal, managed identity, group, or
// user). It does NOT create the principal - create or register that first, then
// pass its object id as `principalId`.
//
// Nothing is hardcoded: the subscription id and the principal id are parameters;
// the role definition id defaults to the well-known built-in "Cost Management
// Reader" GUID but can be overridden.
//
// Deploy (subscription scope):
//   az deployment sub create \
//     --location <LOCATION> \
//     --template-file iac/azure_cost_reader.bicep \
//     --parameters subscriptionId=<SUBSCRIPTION_ID> principalId=<PRINCIPAL_OBJECT_ID>
// ----------------------------------------------------------------------------

targetScope = 'subscription'

@description('Azure subscription id the role assignment is scoped to.')
param subscriptionId string

@description('Object (principal) id of the existing identity to grant read-only cost access to.')
param principalId string

@description('Principal type of principalId. Use ServicePrincipal for an SP/managed identity.')
@allowed([
  'ServicePrincipal'
  'User'
  'Group'
  'ForeignGroup'
  'Device'
])
param principalType string = 'ServicePrincipal'

@description('Built-in role definition id. Defaults to the "Cost Management Reader" role GUID.')
param roleDefinitionId string = '72fafb9e-0641-4937-9268-a91bfd8191a3'

var roleDefinitionResourceId = subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roleDefinitionId)

// A deterministic GUID keeps the deployment idempotent: re-deploying with the
// same inputs targets the same assignment instead of creating a duplicate.
resource costReaderAssignment 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(subscriptionId, principalId, roleDefinitionId)
  properties: {
    roleDefinitionId: roleDefinitionResourceId
    principalId: principalId
    principalType: principalType
  }
}

output roleAssignmentId string = costReaderAssignment.id
output assignedRoleDefinitionId string = roleDefinitionResourceId
