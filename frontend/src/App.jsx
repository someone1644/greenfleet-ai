import React, { useState, useEffect, useCallback, useMemo } from 'react'
import Sidebar from './components/common/Sidebar.jsx'
import PlanToolbar from './components/plan/PlanToolbar.jsx'
import OrdersSubpanel from './components/plan/OrdersSubpanel.jsx'
import RoutesSubpanel from './components/plan/RoutesSubpanel.jsx'
import TimelineSubpanel from './components/plan/TimelineSubpanel.jsx'
import LiveTab from './components/live/LiveTab.jsx'
import AnalyticsTab from './components/analytics/AnalyticsTab.jsx'
import SettingsTab from './components/settings/SettingsTab.jsx'
import WhyModal from './components/plan/WhyModal.jsx'
import WhatIfModal from './components/plan/WhatIfModal.jsx'
import ScenarioModal from './components/plan/ScenarioModal.jsx'
import ShiftSummaryModal from './components/plan/ShiftSummaryModal.jsx'
import AddOrderModal from './components/plan/AddOrderModal.jsx'
import api from './services/api.js'

// ---------------------------------------------------------------------------
// Adapters: backend VehicleModel/RouteModel/AssignmentModel -> the shape the
// existing UI components already render (id/type/fuel/capacity/efficiency/
// co2Factor for vehicles; id/area/distanceKm/demand/traffic/priority for
// routes). Keeping this mapping at the App.jsx boundary means no downstream
// component needs to change even though the real fields differ.
// ---------------------------------------------------------------------------
const CO2_FACTORS_BY_FUEL = {
  Diesel: 2.68,
  Petrol: 2.31,
  Hybrid: 2.31, // burns petrol; its saving is in the fuel prediction
  CNG: 1.95,
  Electric: 0.45,
  EV: 0.45,
}

function trafficLabel(trafficFactor) {
  if (trafficFactor <= 1.12) return 'Low'
  if (trafficFactor <= 1.22) return 'Medium'
  return 'High'
}

function priorityLabel(priority) {
  if (priority <= 1) return 'Standard'
  if (priority === 2) return 'High'
  return 'Critical'
}

function mapVehicle(v) {
  return {
    id: v.vehicle_id,
    driver: `Driver ${(v.vehicle_id.match(/\d+/) || ['000'])[0]}`,
    type: v.vehicle_type,
    fuel: v.fuel_type,
    capacity: v.max_payload_kg,
    efficiency: v.fuel_efficiency_kmpl ?? null,
    co2Factor: CO2_FACTORS_BY_FUEL[v.fuel_type] || 2.5,
    availableNormally: v.available,
  }
}

function mapRoute(r) {
  return {
    id: r.route_id,
    area: r.destination || r.origin,
    distanceKm: r.distance_km,
    demand: r.required_payload_kg,
    traffic: trafficLabel(r.traffic_factor),
    priority: priorityLabel(r.priority),
  }
}

function mapAssignments(list = []) {
  const map = {}
  const details = {}
  list.forEach((a) => {
    if (a.status !== 'assigned') return
    if (!map[a.vehicle_id]) map[a.vehicle_id] = []
    map[a.vehicle_id].push(a.route_id)
    details[`${a.vehicle_id}:${a.route_id}`] = {
      fuelL: a.predicted_fuel_l || 0,
      co2Kg: a.estimated_co2_kg || 0,
      costINR: a.operating_cost || 0,
      fuelLowerL: a.fuel_lower_l ?? null,
      fuelUpperL: a.fuel_upper_l ?? null,
      riskAdjustedFuelL: a.risk_adjusted_fuel_l ?? null,
    }
  })
  return { map, details }
}

function mapScenario(backendScenario) {
  if (backendScenario === 'peak_demand') return 'peak'
  if (backendScenario === 'high_traffic') return 'traffic'
  return 'normal'
}

// KPIs are summed from the backend's per-assignment predictions, so the
// baseline and optimised figures always come from the same model output.
function kpisFromAssignments(list = [], vehicles = [], inefficientTrips = null) {
  const assigned = list.filter((a) => a.status === 'assigned' && a.predicted_fuel_l != null)
  const fuelL = assigned.reduce((s, a) => s + (a.predicted_fuel_l || 0), 0)
  const co2Kg = assigned.reduce((s, a) => s + (a.estimated_co2_kg || 0), 0)
  const costINR = assigned.reduce((s, a) => s + (a.operating_cost || 0), 0)
  const available = vehicles.filter((v) => v.available).length
  const utilisationPct = available ? (new Set(assigned.map((a) => a.vehicle_id)).size / available) * 100 : 0
  return { fuelL, co2Kg, costINR, utilisationPct, inefficientTrips }
}

// Backend has no sub-stop/order model — synthesize a couple of display-only
// stops per route so the Orders sub-tab still has something to show.
function deriveOrders(routes) {
  const orders = []
  routes.forEach((r) => {
    const stopCount = 2 + (r.id.charCodeAt(r.id.length - 1) % 2)
    for (let i = 1; i <= stopCount; i++) {
      orders.push({
        id: `ORD-${r.id}-${i}`,
        route: r.id,
        loc: `${r.area} Stop ${i}`,
        boxes: Math.max(1, Math.round(r.demand / (stopCount * 50))),
        dur: 6 + i * 2,
        priority: r.priority,
      })
    }
  })
  return orders
}

export default function App() {
  const [activeTab, setActiveTab] = useState('plan')
  const [activeSubtab, setActiveSubtab] = useState('routes')
  const [analyticsCategory, setAnalyticsCategory] = useState('vehicle_fuel')
  const [selectedDate, setSelectedDate] = useState(() => new Date().toISOString().slice(0, 10))
  const [addOrderModalOpen, setAddOrderModalOpen] = useState(false)
  const [isRunning, setIsRunning] = useState(false)
  const [isLocked, setIsLocked] = useState(false)
  const [toastMessage, setToastMessage] = useState(null)
  const [selectedVehicleId, setSelectedVehicleId] = useState(null)
  const [selectedRouteId, setSelectedRouteId] = useState(null)

  // Decision Support & Explainability Modal States
  const [whyModalOpen, setWhyModalOpen] = useState(false)
  const [whyVehicleId, setWhyVehicleId] = useState(null)
  const [whyLoading, setWhyLoading] = useState(false)
  const [whyData, setWhyData] = useState(null)
  const [whyError, setWhyError] = useState(null)
  const [whatIfModalOpen, setWhatIfModalOpen] = useState(false)
  const [scenarioModalOpen, setScenarioModalOpen] = useState(false)
  const [shiftSummaryModalOpen, setShiftSummaryModalOpen] = useState(false)
  const [recommendation, setRecommendation] = useState(null)
  const [economics, setEconomics] = useState(null)

  // Backend simulation state (single source of truth for fleet, routes, plans)
  const [simState, setSimState] = useState(null)
  const [loadError, setLoadError] = useState(null)
  const [extraOrders, setExtraOrders] = useState([])
  const [unscheduledIds, setUnscheduledIds] = useState([])
  const [solverLogs, setSolverLogs] = useState([])

  const showToast = useCallback((msg) => {
    setToastMessage(msg)
    setTimeout(() => {
      setToastMessage(null)
    }, 2800)
  }, [])

  const vehicles = useMemo(() => (simState?.vehicles || []).map(mapVehicle), [simState])
  const currentRoutes = useMemo(() => (simState?.routes || []).map(mapRoute), [simState])
  const scenario = mapScenario(simState?.scenario)
  const isOptimized = simState?.benchmark != null && (simState?.greenflow_assignments || []).length > 0
  const benchmark = simState?.benchmark || null

  const baseline = useMemo(() => mapAssignments(simState?.baseline_assignments || []), [simState])
  const optimised = useMemo(() => mapAssignments(simState?.greenflow_assignments || []), [simState])
  const baselineAssignment = baseline.map
  const assignment = isOptimized ? optimised.map : baseline.map
  const assignmentDetails = isOptimized ? optimised.details : baseline.details

  const baselineKpis = useMemo(
    () => kpisFromAssignments(
      simState?.baseline_assignments, simState?.vehicles,
      benchmark ? benchmark.baseline.inefficient_assignments_count : null,
    ),
    [simState, benchmark],
  )
  const kpis = useMemo(
    () => (isOptimized
      ? kpisFromAssignments(
          simState?.greenflow_assignments, simState?.vehicles,
          benchmark ? benchmark.greenflow.inefficient_assignments_count : null,
        )
      : baselineKpis),
    [simState, benchmark, isOptimized, baselineKpis],
  )

  const orders = useMemo(() => {
    const derived = deriveOrders(currentRoutes)
    return [...extraOrders, ...derived].map((o) => (unscheduledIds.includes(o.id) ? { ...o, route: '—' } : o))
  }, [currentRoutes, extraOrders, unscheduledIds])

  // Apply a SimulationStateResponse from the backend and refresh derived panels.
  const applyState = useCallback(async (state) => {
    setSimState(state)
    setLoadError(null)
    const optimisedNow = (state.greenflow_assignments || []).length > 0
    if (!optimisedNow) {
      setEconomics(null)
      return
    }
    try {
      const [rec, econ] = await Promise.all([api.getRecommendation(), api.getEconomics()])
      setRecommendation(rec)
      setEconomics(econ)
    } catch (err) {
      setRecommendation(null)
      setEconomics(null)
      showToast(`Could not load recommendation: ${err.message}`)
    }
  }, [showToast])

  const loadState = useCallback(async () => {
    try {
      await applyState(await api.getSimulationState())
    } catch (err) {
      setLoadError(err.message)
    }
  }, [applyState])

  useEffect(() => {
    loadState()
  }, [loadState])

  // Pre-optimisation banner: describes the live state, with no projected figures.
  const pendingRecommendation = useMemo(() => {
    if (!simState || isOptimized) return null
    const down = vehicles.filter((v) => v.availableNormally === false).length
    const unassigned = (simState.baseline_assignments || []).filter((a) => a.status !== 'assigned').length
    return {
      urgency_level: scenario === 'normal' ? 'INFO' : 'CAUTION',
      status_badge: scenario === 'peak' ? 'PEAK DEMAND SURGE' : scenario === 'traffic' ? 'HIGH TRAFFIC' : 'STANDARD OPERATIONS',
      problem_diagnosis: `${currentRoutes.length} routes, ${vehicles.length - down}/${vehicles.length} vehicles available` +
        (unassigned ? `, ${unassigned} route(s) unassigned by the baseline heuristic.` : '. Baseline heuristic dispatch active.'),
      recommended_action: 'Run the optimizer to compare against the baseline plan.',
      expected_impact: { co2_avoided: '—', fuel_saved: '—', direct_fuel_saving: '—' },
    }
  }, [simState, isOptimized, vehicles, currentRoutes, scenario])

  const handleDateChange = (newDate) => {
    setSelectedDate(newDate)
    showToast(`Planning shift date set to ${newDate}`)
  }

  const handleSaveOrder = (newOrder) => {
    setExtraOrders((prev) => [newOrder, ...prev])
    showToast(`Order ${newOrder.id} (${newOrder.loc}, ${newOrder.boxes} boxes) created`)
  }

  const handleCopyOrders = (copiedList) => {
    showToast(`Copied ${copiedList.length} order(s) JSON to clipboard`)
  }

  const handleUnscheduleOrders = (orderIds) => {
    if (orderIds.length === 0) {
      showToast('Select orders using the checkboxes first')
      return
    }
    setUnscheduledIds((prev) => [...new Set([...prev, ...orderIds])])
    showToast(`${orderIds.length} order(s) unscheduled to draft pool`)
  }

  // Handle Opening Why? Explanation Drawer
  const handleOpenWhy = async (vehicleId) => {
    setWhyVehicleId(vehicleId)
    setWhyModalOpen(true)
    setWhyLoading(true)
    setWhyData(null)
    setWhyError(null)

    try {
      setWhyData(await api.getAssignmentExplanation(vehicleId))
    } catch (err) {
      setWhyError(err.message)
    } finally {
      setWhyLoading(false)
    }
  }

  // Runs a backend call that returns a SimulationStateResponse.
  const runStateAction = async (action, successMsg) => {
    setIsRunning(true)
    try {
      const state = await action()
      await applyState(state)
      if (successMsg) showToast(successMsg)
      return state
    } catch (err) {
      showToast(`Backend error: ${err.message}`)
      return null
    } finally {
      setIsRunning(false)
    }
  }

  // Plan Routes: runs the backend optimizer on the active scenario.
  const handlePlanRoutes = async () => {
    if (isLocked) {
      showToast('Plan is locked against edits')
      return
    }
    setSolverLogs(['Running optimizer on the backend…'])
    const started = performance.now()
    const state = await runStateAction(() => api.runOptimization(), 'Plan updated — routes re-optimised')
    if (!state) {
      setSolverLogs(['Optimization request failed.'])
      return
    }
    const bm = state.benchmark
    const assigned = (state.greenflow_assignments || []).length
    const logs = [
      `Status: ${state.status}`,
      `Assigned ${assigned} of ${state.routes.length} routes (${((performance.now() - started) / 1000).toFixed(2)} s round trip)`,
    ]
    if (bm) {
      logs.push(`Fuel ${bm.baseline.total_fuel_l} → ${bm.greenflow.total_fuel_l} L (${bm.fuel_saved_l >= 0 ? '−' : '+'}${Math.abs(bm.fuel_saved_l)} L)`)
      logs.push(`CO₂ ${bm.baseline.estimated_co2_kg} → ${bm.greenflow.estimated_co2_kg} kg`)
    }
    setSolverLogs(logs)
  }

  const handleSimulatePeak = () => {
    setSolverLogs([])
    runStateAction(() => api.simulatePeak(), 'Peak demand scenario loaded from backend')
  }

  const handleReset = () => {
    setIsLocked(false)
    setSolverLogs([])
    setUnscheduledIds([])
    setExtraOrders([])
    runStateAction(() => api.resetSimulation(), 'Simulation reset to normal baseline demand')
  }

  return (
    <div className="app-shell">
      {/* Toast Alert */}
      {toastMessage && (
        <div className="toast visible" role="alert">
          {toastMessage}
        </div>
      )}

      {/* Navigation Sidebar */}
      <Sidebar
        activeTab={activeTab}
        onTabChange={setActiveTab}
        activeSubtab={activeSubtab}
        onSubtabChange={setActiveSubtab}
        analyticsCategory={analyticsCategory}
        onAnalyticsCategoryChange={setAnalyticsCategory}
        scenario={scenario}
        isOptimized={isOptimized}
        isRunning={isRunning}
      />

      {/* Main Content Area */}
      <div className="main-area">
        {loadError && (
          <div className="backend-error" role="alert">
            Cannot reach the GreenFleet backend at {api.BASE_URL}: {loadError}.{' '}
            Start it with <code>uvicorn backend.app.main:app --port 8000</code>, then{' '}
            <button type="button" onClick={loadState}>retry</button>.
          </div>
        )}
        {/* TAB 1: Plan and Optimize */}
        {activeTab === 'plan' && (
          <main className="tab-panel active">
            <PlanToolbar
              isRunning={isRunning}
              isLocked={isLocked}
              selectedDate={selectedDate}
              onDateChange={handleDateChange}
              onPlanRoutes={handlePlanRoutes}
              onSimulatePeak={handleSimulatePeak}
              onReset={handleReset}
              onImportOrders={() => showToast(`Imported ${orders.length} orders for ${selectedDate}`)}
              onShareRoutes={() => showToast('Route links broadcast to driver portals')}
              onRefresh={async () => {
                await loadState()
                showToast('Plan & baseline metrics refreshed')
              }}
              onToggleLock={() => {
                setIsLocked(!isLocked)
                showToast(!isLocked ? 'Plan locked against edits' : 'Plan unlocked for editing')
              }}
              onOpenWhatIf={() => setWhatIfModalOpen(true)}
              onOpenScenarios={() => setScenarioModalOpen(true)}
              onOpenShiftSummary={() => setShiftSummaryModalOpen(true)}
            />

            {/* Sub-Tabs */}
            {activeSubtab === 'orders' && (
              <OrdersSubpanel
                orders={orders}
                scenario={scenario}
                onAddOrder={() => setAddOrderModalOpen(true)}
                onCopyOrders={handleCopyOrders}
                onUnscheduleOrders={handleUnscheduleOrders}
              />
            )}

            {activeSubtab === 'routes' && (
              <RoutesSubpanel
                vehicles={vehicles}
                routes={currentRoutes}
                assignment={assignment}
                baselineAssignment={baselineAssignment}
                isOptimized={isOptimized}
                scenario={scenario}
                kpis={kpis}
                baselineKpis={baselineKpis}
                solverLogs={solverLogs}
                selectedVehicleId={selectedVehicleId}
                selectedRouteId={selectedRouteId}
                onSelectVehicle={(id) => {
                  setSelectedVehicleId(id)
                  setSelectedRouteId(null)
                }}
                onSelectRoute={(id) => {
                  setSelectedRouteId(id)
                  setSelectedVehicleId(null)
                }}
                onOpenWhy={handleOpenWhy}
                recommendation={isOptimized ? recommendation : pendingRecommendation}
                assignmentDetails={assignmentDetails}
              />
            )}

            {activeSubtab === 'timeline' && (
              <TimelineSubpanel
                vehicles={vehicles}
                assignment={assignment}
                orders={orders}
              />
            )}
          </main>
        )}

        {/* TAB 2: Live Tracking & Driver Portal */}
        {activeTab === 'live' && (
          <LiveTab
            vehicles={vehicles}
            routes={currentRoutes}
            assignment={assignment}
            orders={orders}
            onShowToast={showToast}
          />
        )}

        {/* TAB 3: Analytics */}
        {activeTab === 'analytics' && (
          <AnalyticsTab
            activeCategory={analyticsCategory}
            vehicles={vehicles}
            assignment={assignment}
            baselineAssignment={baselineAssignment}
            assignmentDetails={assignmentDetails}
            baselineDetails={baseline.details}
            orders={orders}
            isOptimized={isOptimized}
            scenario={scenario}
          />
        )}

        {/* TAB 4: Settings */}
        {activeTab === 'settings' && <SettingsTab />}

        {/* Global Footer */}
        <footer className="footer">
          <span>GreenFleet AI · Fleet Optimisation Console</span>
        </footer>
      </div>

      {/* Decision Support & Explainability Modals */}
      <WhyModal
        isOpen={whyModalOpen}
        onClose={() => setWhyModalOpen(false)}
        explanation={whyData}
        error={whyError}
        vehicleId={whyVehicleId}
        loading={whyLoading}
      />

      <WhatIfModal
        isOpen={whatIfModalOpen}
        onClose={() => setWhatIfModalOpen(false)}
      />

      <ScenarioModal
        isOpen={scenarioModalOpen}
        onClose={() => setScenarioModalOpen(false)}
      />

      <ShiftSummaryModal
        isOpen={shiftSummaryModalOpen}
        onClose={() => setShiftSummaryModalOpen(false)}
        kpis={kpis}
        baselineKpis={baselineKpis}
        scenario={scenario}
        vehicles={vehicles}
        routes={currentRoutes}
        assignment={assignment}
        economics={economics}
        isOptimized={isOptimized}
        onNavigateToLedger={() => {
          setActiveTab('analytics')
          setAnalyticsCategory('carbon_ledger')
        }}
      />

      <AddOrderModal
        isOpen={addOrderModalOpen}
        onClose={() => setAddOrderModalOpen(false)}
        onSaveOrder={handleSaveOrder}
        availableRoutes={currentRoutes}
      />
    </div>
  )
}

