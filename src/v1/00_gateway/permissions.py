"""
The gateway's permission codes, as identity's catalog names them. The CEO Command Center is an
Insight screen assembled here; every service it reads still checks its own summary permission.
"""

# Open the Command Center and see its non-financial cards.
CEO_DASHBOARD_READ = "insight.ceo_dashboard.read"
# Also see payroll, expenses, profit, margins, budgets and investments. Without it the gateway
# leaves those figures out of the response.
CEO_DASHBOARD_FINANCIALS = "insight.ceo_dashboard.financials"
# A project's money month by month (retainer plan B5): fees billed, ad spend, costs and profit.
# Finance's code: a project's costs from the books are shown only to someone who may see expenses.
FINANCE_EXPENSE_READ = "finance.expense.read"
PROJECT_PROFIT_READ = "insight.project_profit.read"
# The Retainers screen (B6): every ongoing contract's fee, MRR and how it moved, billing and delivery.
RETAINERS_READ = "insight.retainers.read"
# A project's team cost person by person (project money view, data import plan D). Without it only the team total
# and the number of people are shown. People's code, as Identity's catalog names it.
PEOPLE_COMPENSATION_READ = "people.compensation.read"
