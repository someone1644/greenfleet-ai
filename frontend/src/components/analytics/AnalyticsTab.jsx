import React, { useEffect, useState } from 'react'
import CarbonLedgerPanel from './CarbonLedgerPanel.jsx'
import api from '../../services/api.js'

// Every view here is built from data the app actually has: the backend's
// baseline and optimised plans, the order list in the Plan tab, logged
// driving telemetry and the carbon ledger of optimisation runs. The backend
// does not record trip outcomes (actual durations, arrival times, delivered
// orders), so there are no views for those.

function EmptyNote({ children }) {
  return <p className="detail-empty" style={{ marginTop: '12px' }}>{children}</p>
}

function fuelFor(vehicleId, routeIds, details) {
  return (routeIds || []).reduce((sum, rid) => sum + (details[`${vehicleId}:${rid}`]?.fuelL || 0), 0)
}

function VehicleFuelView({ vehicles, baselineAssignment, assignment, baselineDetails, assignmentDetails, isOptimized }) {
  const rows = vehicles
    .map((v) => {
      const baseRoutes = baselineAssignment[v.id] || []
      const planRoutes = assignment[v.id] || []
      return {
        id: v.id,
        type: v.type,
        fuel: v.fuel,
        baseRoutes,
        planRoutes,
        baseFuel: fuelFor(v.id, baseRoutes, baselineDetails),
        planFuel: fuelFor(v.id, planRoutes, assignmentDetails),
      }
    })
    .filter((r) => r.baseRoutes.length || r.planRoutes.length)

  if (rows.length === 0) return <EmptyNote>No vehicles are assigned in the current plan.</EmptyNote>

  const max = Math.max(...rows.map((r) => Math.max(r.baseFuel, r.planFuel)), 1)
  return (
    <div className="panel analytics-chart-card">
      <div className="analytics-title-row">
        <h2>Predicted Fuel by Vehicle</h2>
        <span>{isOptimized ? 'Baseline plan vs optimised plan' : 'Baseline plan (run the optimizer to compare)'}</span>
      </div>
      <table className="data-table" style={{ marginTop: '12px' }}>
        <thead>
          <tr>
            <th>Vehicle</th>
            <th>Baseline route</th>
            <th>Baseline fuel</th>
            {isOptimized && <th>Optimised route</th>}
            {isOptimized && <th>Optimised fuel</th>}
            <th style={{ width: '28%' }}></th>
          </tr>
        </thead>
        <tbody>
          {rows.map((r) => (
            <tr key={r.id}>
              <td>
                <span className="row-name">{r.id}</span>
                <span className="row-sub">{r.type} · {r.fuel}</span>
              </td>
              <td className="mono">{r.baseRoutes.join(', ') || '—'}</td>
              <td className="mono">{r.baseRoutes.length ? `${r.baseFuel.toFixed(1)} L` : '—'}</td>
              {isOptimized && <td className="mono">{r.planRoutes.join(', ') || '—'}</td>}
              {isOptimized && <td className="mono">{r.planRoutes.length ? `${r.planFuel.toFixed(1)} L` : '—'}</td>}
              <td>
                <div className="gauge-track" title="Baseline">
                  <div className="gauge-fill" style={{ width: `${(r.baseFuel / max) * 100}%`, background: '#8A96A6' }}></div>
                </div>
                {isOptimized && (
                  <div className="gauge-track" style={{ marginTop: '3px' }} title="Optimised">
                    <div className="gauge-fill" style={{ width: `${(r.planFuel / max) * 100}%`, background: '#1E8E3E' }}></div>
                  </div>
                )}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      <p className="detail-empty" style={{ marginTop: '8px' }}>
        Figures are model predictions for the current scenario, not measured fuel use.
      </p>
    </div>
  )
}

function OrderStatusView({ orders }) {
  const unscheduled = orders.filter((o) => o.route === '—')
  const scheduled = orders.length - unscheduled.length
  const byPriority = ['Critical', 'High', 'Standard'].map((p) => ({
    priority: p,
    count: orders.filter((o) => o.priority === p && o.route !== '—').length,
  }))
  const pct = orders.length ? (scheduled / orders.length) * 100 : 0

  return (
    <>
      <div className="analytics-summary-row">
        <div className="kpi-card"><span className="kpi-label">Total orders</span><div className="kpi-value-row"><span className="kpi-value">{orders.length}</span></div></div>
        <div className="kpi-card"><span className="kpi-label">Scheduled</span><div className="kpi-value-row"><span className="kpi-value">{scheduled}</span></div></div>
        <div className="kpi-card"><span className="kpi-label">Unscheduled</span><div className="kpi-value-row"><span className="kpi-value">{unscheduled.length}</span></div></div>
        <div className="kpi-card"><span className="kpi-label">Scheduled share</span><div className="kpi-value-row"><span className="kpi-value">{pct.toFixed(0)}%</span></div></div>
      </div>
      <div className="panel analytics-chart-card">
        <div className="analytics-title-row">
          <h2>Scheduled Orders by Priority</h2>
          <span>Current plan</span>
        </div>
        <div style={{ display: 'grid', gridTemplateColumns: 'repeat(3, 1fr)', gap: '12px', marginTop: '16px' }}>
          {byPriority.map((p) => (
            <div key={p.priority} className="gauge-card">
              <div className="gauge-label">{p.priority}</div>
              <div className="gauge-value">{p.count}</div>
              <div className="gauge-track">
                <div className="gauge-fill" style={{ width: `${scheduled ? (p.count / scheduled) * 100 : 0}%` }}></div>
              </div>
            </div>
          ))}
        </div>
        <p className="detail-empty" style={{ marginTop: '12px' }}>
          Delivery outcomes (completed, late, cancelled) are not tracked yet, so this shows planning status only.
        </p>
      </div>
    </>
  )
}

function UnscheduledView({ orders }) {
  const unscheduled = orders.filter((o) => o.route === '—')
  return (
    <div className="panel analytics-chart-card">
      <div className="analytics-title-row">
        <h2>Unscheduled Orders</h2>
        <span>Orders taken off a route in the Plan tab</span>
      </div>
      {unscheduled.length === 0 ? (
        <EmptyNote>No orders are unscheduled. Use “Unschedule” in Plan → Orders to move orders to the draft pool.</EmptyNote>
      ) : (
        <table className="data-table" style={{ marginTop: '12px' }}>
          <thead>
            <tr><th>Order</th><th>Location</th><th>Priority</th><th>Boxes</th></tr>
          </thead>
          <tbody>
            {unscheduled.map((o) => (
              <tr key={o.id}>
                <td className="mono">{o.id}</td>
                <td>{o.loc}</td>
                <td>{o.priority}</td>
                <td className="mono">{o.boxes}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </div>
  )
}

function DriverBehaviourView({ vehicles }) {
  const [scores, setScores] = useState(null)
  const [error, setError] = useState(null)
  const idsKey = vehicles.map((v) => v.id).join(',')

  useEffect(() => {
    let cancelled = false
    const ids = idsKey ? idsKey.split(',') : []
    Promise.all(ids.map((id) => api.getTelemetryScore(id)))
      .then((res) => { if (!cancelled) { setScores(res); setError(null) } })
      .catch((err) => { if (!cancelled) setError(err.message) })
    return () => { cancelled = true }
  }, [idsKey])

  if (error) return <EmptyNote>Could not load driving scores: {error}</EmptyNote>
  if (!scores) return <EmptyNote>Loading driving scores…</EmptyNote>

  const logged = scores.filter((s) => s.sample_count > 0)
  const avg = logged.length ? logged.reduce((s, x) => s + x.rolling_score, 0) / logged.length : null
  const worst = logged.length ? logged.reduce((a, b) => (a.rolling_score <= b.rolling_score ? a : b)) : null

  return (
    <>
      <div className="analytics-summary-row">
        <div className="kpi-card"><span className="kpi-label">Vehicles with telemetry</span><div className="kpi-value-row"><span className="kpi-value">{logged.length} / {scores.length}</span></div></div>
        <div className="kpi-card"><span className="kpi-label">Average score</span><div className="kpi-value-row"><span className="kpi-value">{avg == null ? '—' : avg.toFixed(0)}</span></div></div>
        <div className="kpi-card"><span className="kpi-label">Lowest score</span><div className="kpi-value-row"><span className="kpi-value">{worst ? `${worst.vehicle_id} · ${worst.rolling_score.toFixed(0)}` : '—'}</span></div></div>
      </div>
      <div className="panel analytics-chart-card">
        <div className="analytics-title-row">
          <h2>Driving Behaviour Score by Vehicle</h2>
          <span>Rolling score from logged telemetry (0–100)</span>
        </div>
        {logged.length === 0 ? (
          <EmptyNote>No driving telemetry has been logged yet. Scores appear once samples are sent from the Live tab or to POST /api/telemetry/&#123;vehicle_id&#125;.</EmptyNote>
        ) : (
          <table className="data-table" style={{ marginTop: '12px' }}>
            <thead>
              <tr><th>Vehicle</th><th>Score</th><th>Samples</th><th>Fuel multiplier</th><th style={{ width: '30%' }}></th></tr>
            </thead>
            <tbody>
              {logged.map((s) => (
                <tr key={s.vehicle_id}>
                  <td className="mono">{s.vehicle_id}</td>
                  <td className="mono">{s.rolling_score.toFixed(0)}</td>
                  <td className="mono">{s.sample_count}</td>
                  <td className="mono">×{s.behavior_multiplier.toFixed(2)}</td>
                  <td>
                    <div className="gauge-track">
                      <div className="gauge-fill" style={{ width: `${s.rolling_score}%`, background: s.rolling_score >= 80 ? '#1E8E3E' : '#E58A00' }}></div>
                    </div>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </div>
    </>
  )
}

function PlanHistoryView({ isOptimized }) {
  const [ledger, setLedger] = useState(null)
  const [error, setError] = useState(null)

  useEffect(() => {
    let cancelled = false
    api.getCarbonLedger()
      .then((res) => { if (!cancelled) { setLedger(res); setError(null) } })
      .catch((err) => { if (!cancelled) setError(err.message) })
    return () => { cancelled = true }
  }, [isOptimized])

  if (error) return <EmptyNote>Could not load plan history: {error}</EmptyNote>
  if (!ledger) return <EmptyNote>Loading plan history…</EmptyNote>

  const records = [...(ledger.records || [])].reverse()
  return (
    <div className="panel analytics-chart-card">
      <div className="analytics-title-row">
        <h2>Plan History</h2>
        <span>Optimisation runs since the backend last started or was reset</span>
      </div>
      {records.length === 0 ? (
        <EmptyNote>No optimisation runs yet. Click “Plan Routes” to record one.</EmptyNote>
      ) : (
        <table className="data-table" style={{ marginTop: '12px' }}>
          <thead>
            <tr><th>Run</th><th>Time</th><th>Scenario</th><th>Baseline CO₂</th><th>Optimised CO₂</th><th>Avoided</th></tr>
          </thead>
          <tbody>
            {records.map((r) => (
              <tr key={r.ledger_id}>
                <td className="mono">{r.run_id}</td>
                <td className="mono">{new Date(r.timestamp).toLocaleString()}</td>
                <td>{r.scenario}</td>
                <td className="mono">{r.baseline_co2_kg.toFixed(1)} kg</td>
                <td className="mono">{r.optimised_co2_kg.toFixed(1)} kg</td>
                <td className="mono">{r.co2_avoided_kg.toFixed(1)} kg</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </div>
  )
}

export default function AnalyticsTab({
  activeCategory = 'vehicle_fuel',
  vehicles = [],
  assignment = {},
  baselineAssignment = {},
  assignmentDetails = {},
  baselineDetails = {},
  orders = [],
  isOptimized = false,
  scenario = 'normal',
}) {
  const [driverFilter, setDriverFilter] = useState('all')
  const shownVehicles = driverFilter === 'all' ? vehicles : vehicles.filter((v) => v.id === driverFilter)
  const usesDriverFilter = activeCategory === 'vehicle_fuel' || activeCategory === 'driver_behaviour'

  const renderContent = () => {
    switch (activeCategory) {
      case 'carbon_ledger':
        return <CarbonLedgerPanel isOptimized={isOptimized} scenario={scenario} />
      case 'order_status':
        return <OrderStatusView orders={orders} />
      case 'unscheduled':
        return <UnscheduledView orders={orders} />
      case 'driver_behaviour':
        return <DriverBehaviourView vehicles={shownVehicles} />
      case 'plan_history':
        return <PlanHistoryView isOptimized={isOptimized} />
      case 'vehicle_fuel':
      default:
        return (
          <VehicleFuelView
            vehicles={shownVehicles}
            baselineAssignment={baselineAssignment}
            assignment={assignment}
            baselineDetails={baselineDetails}
            assignmentDetails={assignmentDetails}
            isOptimized={isOptimized}
          />
        )
    }
  }

  return (
    <main className="tab-panel active">
      <div className="analytics-grid">
        <div className="analytics-content">
          {renderContent()}
        </div>

        {usesDriverFilter && (
          <aside className="analytics-filters-aside">
            <h3>Filters</h3>
            <div className="filter-field">
              <label htmlFor="analytics-vehicle-filter">Vehicle</label>
              <select id="analytics-vehicle-filter" value={driverFilter} onChange={(e) => setDriverFilter(e.target.value)}>
                <option value="all">All vehicles</option>
                {vehicles.map((v) => (
                  <option key={v.id} value={v.id}>{v.id} · {v.type}</option>
                ))}
              </select>
            </div>
          </aside>
        )}
      </div>
    </main>
  )
}
