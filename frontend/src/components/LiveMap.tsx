import { useEffect, useMemo, useRef, useState } from "react";
import L from "leaflet";
import { AlertTriangle, Map as MapIcon, Navigation } from "lucide-react";
import type { DemoOrderSummary, DemoRiderSummary } from "../types";

interface LiveMapProps {
  riders: DemoRiderSummary[];
  orders: DemoOrderSummary[];
  selectedOrder: DemoOrderSummary | null;
  onSelectOrder: (orderId: string) => void;
}

const DEFAULT_CENTER: [number, number] = [22.5726, 88.3639];

export function LiveMap({ riders, orders, selectedOrder, onSelectOrder }: LiveMapProps) {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const mapRef = useRef<L.Map | null>(null);
  const layerGroupRef = useRef<L.LayerGroup | null>(null);
  const [tileFailed, setTileFailed] = useState(false);
  const [forceSvg, setForceSvg] = useState(false);

  const showSvgFallback = tileFailed || forceSvg;

  const restaurants = useMemo(() => {
    const map = new Map<string, { id: string; lat: number; lng: number }>();
    for (const o of orders) {
      if (!map.has(o.restaurant_id)) {
        map.set(o.restaurant_id, {
          id: o.restaurant_id,
          lat: o.pickup_lat,
          lng: o.pickup_lng,
        });
      }
    }
    return Array.from(map.values());
  }, [orders]);

  // Initialize Leaflet map once when not using SVG fallback.
  useEffect(() => {
    if (showSvgFallback || !containerRef.current || mapRef.current) return;

    const map = L.map(containerRef.current, {
      center: DEFAULT_CENTER,
      zoom: 13,
      zoomControl: true,
      attributionControl: true,
    });

    const tileLayer = L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png", {
      attribution: "&copy; OpenStreetMap contributors",
      maxZoom: 18,
    });
    let errorCount = 0;
    tileLayer.on("tileerror", () => {
      errorCount += 1;
      if (errorCount >= 3) {
        setTileFailed(true);
      }
    });
    tileLayer.addTo(map);

    layerGroupRef.current = L.layerGroup().addTo(map);
    mapRef.current = map;

    return () => {
      map.remove();
      mapRef.current = null;
      layerGroupRef.current = null;
    };
  }, [showSvgFallback]);

  // Render markers and selected route polyline onto Leaflet layer.
  useEffect(() => {
    const layer = layerGroupRef.current;
    const map = mapRef.current;
    if (showSvgFallback || !layer || !map) return;

    layer.clearLayers();

    for (const rest of restaurants) {
      L.circleMarker([rest.lat, rest.lng], {
        radius: 7,
        color: "#171717",
        weight: 2,
        fillColor: "#F59E0B",
        fillOpacity: 0.95,
      })
        .bindTooltip(`Restaurant ${rest.id.slice(0, 6)}`, { direction: "top" })
        .addTo(layer);
    }

    for (const ord of orders) {
      if (ord.status === "DELIVERED") continue;
      const isSelected = selectedOrder?.order_id === ord.order_id;
      L.circleMarker([ord.delivery_lat, ord.delivery_lng], {
        radius: isSelected ? 7 : 4.5,
        color: isSelected ? "#D93829" : "#525252",
        weight: isSelected ? 2.5 : 1,
        fillColor: isSelected ? "#FEE2E2" : "#E5E5E5",
        fillOpacity: 0.9,
      })
        .on("click", () => onSelectOrder(ord.order_id))
        .bindTooltip(`Order ${ord.order_id.slice(0, 8)} (${ord.status})`, { direction: "top" })
        .addTo(layer);
    }

    for (const rider of riders) {
      const busy = rider.active_order_count > 0;
      const fillColor = !rider.online ? "#A3A3A3" : busy ? "#D93829" : "#16A34A";
      L.circleMarker([rider.lat, rider.lng], {
        radius: busy ? 6 : 4.5,
        color: "#FFFFFF",
        weight: 1.5,
        fillColor,
        fillOpacity: 0.95,
      })
        .bindTooltip(
          `Rider ${rider.rider_id.slice(0, 6)} • ${rider.online ? "online" : "offline"} • ${rider.active_order_count}/${rider.capacity}`,
          { direction: "top" }
        )
        .addTo(layer);
    }

    if (selectedOrder) {
      const pts: [number, number][] = [
        [selectedOrder.pickup_lat, selectedOrder.pickup_lng],
        [selectedOrder.delivery_lat, selectedOrder.delivery_lng],
      ];
      const assignedRider = riders.find((r) => r.rider_id === selectedOrder.rider_id);
      if (assignedRider) {
        pts.unshift([assignedRider.lat, assignedRider.lng]);
      }
      L.polyline(pts, {
        color: "#D93829",
        weight: 3,
        dashArray: "6 6",
        opacity: 0.9,
      }).addTo(layer);
    }
  }, [riders, orders, restaurants, selectedOrder, onSelectOrder, showSvgFallback]);

  // SVG fallback projection bounds.
  const bounds = useMemo(() => {
    const lats: number[] = [];
    const lngs: number[] = [];
    for (const r of riders) {
      lats.push(r.lat);
      lngs.push(r.lng);
    }
    for (const o of orders) {
      lats.push(o.pickup_lat, o.delivery_lat);
      lngs.push(o.pickup_lng, o.delivery_lng);
    }
    if (lats.length === 0) {
      return { minLat: 22.55, maxLat: 22.595, minLng: 88.34, maxLng: 88.39 };
    }
    const padLat = Math.max(0.004, (Math.max(...lats) - Math.min(...lats)) * 0.12);
    const padLng = Math.max(0.004, (Math.max(...lngs) - Math.min(...lngs)) * 0.12);
    return {
      minLat: Math.min(...lats) - padLat,
      maxLat: Math.max(...lats) + padLat,
      minLng: Math.min(...lngs) - padLng,
      maxLng: Math.max(...lngs) + padLng,
    };
  }, [riders, orders]);

  const toXY = (lat: number, lng: number): [number, number] => {
    const x = ((lng - bounds.minLng) / Math.max(0.0001, bounds.maxLng - bounds.minLng)) * 760 + 20;
    const y =
      360 - (((lat - bounds.minLat) / Math.max(0.0001, bounds.maxLat - bounds.minLat)) * 320 + 20);
    return [x, y];
  };

  const selectedRider = selectedOrder
    ? riders.find((r) => r.rider_id === selectedOrder.rider_id)
    : undefined;

  return (
    <div className="overflow-hidden rounded-xl border border-neutral-200 bg-white shadow-sm">
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-neutral-200 px-4 py-3">
        <div className="flex items-center gap-2">
          <MapIcon className="h-4 w-4 text-tomato-600" />
          <h3 className="text-sm font-semibold text-neutral-900">Live Geographic View</h3>
          <span className="rounded-full bg-neutral-100 px-2 py-0.5 text-[11px] font-medium text-neutral-600">
            {showSvgFallback ? "Coordinate Grid Fallback" : "Leaflet / OSM"}
          </span>
        </div>
        <div className="flex flex-wrap items-center gap-3 text-[11px] text-neutral-600">
          <span className="flex items-center gap-1">
            <span className="h-2.5 w-2.5 rounded-full bg-amber-500 ring-1 ring-neutral-900" />
            Restaurant
          </span>
          <span className="flex items-center gap-1">
            <span className="h-2.5 w-2.5 rounded-full bg-emerald-600" />
            Idle Rider
          </span>
          <span className="flex items-center gap-1">
            <span className="h-2.5 w-2.5 rounded-full bg-tomato-600" />
            Busy Rider
          </span>
          <span className="flex items-center gap-1">
            <span className="h-2.5 w-2.5 rounded-full bg-neutral-300 ring-1 ring-neutral-500" />
            Dropoff
          </span>
          <button
            type="button"
            onClick={() => setForceSvg((v) => !v)}
            className="rounded border border-neutral-200 px-2 py-0.5 font-medium text-neutral-700 hover:bg-neutral-50"
          >
            {showSvgFallback ? "Try Map Tiles" : "Grid View"}
          </button>
        </div>
      </div>

      {tileFailed && !forceSvg && (
        <div className="flex items-center gap-2 bg-amber-50 px-4 py-1.5 text-xs text-amber-800 border-b border-amber-200">
          <AlertTriangle className="h-3.5 w-3.5 shrink-0" />
          External map tiles failed to load; switched to interactive coordinate grid fallback.
        </div>
      )}

      {showSvgFallback ? (
        <div className="bg-neutral-50 p-2">
          <svg
            viewBox="0 0 800 380"
            className="h-[340px] w-full rounded-lg border border-neutral-200 bg-white"
            role="img"
            aria-label="Fallback coordinate map of restaurants, orders, and riders"
          >
            {[0, 1, 2, 3, 4].map((i) => (
              <line
                key={`h-${i}`}
                x1={0}
                y1={i * 95}
                x2={800}
                y2={i * 95}
                stroke="#F3F4F6"
                strokeWidth={1}
              />
            ))}
            {[0, 1, 2, 3, 4, 5, 6, 7, 8].map((i) => (
              <line
                key={`v-${i}`}
                x1={i * 100}
                y1={0}
                x2={i * 100}
                y2={380}
                stroke="#F3F4F6"
                strokeWidth={1}
              />
            ))}
            {selectedOrder && (() => {
              const [px, py] = toXY(selectedOrder.pickup_lat, selectedOrder.pickup_lng);
              const [dx, dy] = toXY(selectedOrder.delivery_lat, selectedOrder.delivery_lng);
              const pathParts = selectedRider
                ? `${toXY(selectedRider.lat, selectedRider.lng).join(",")} ${px},${py} ${dx},${dy}`
                : `${px},${py} ${dx},${dy}`;
              return (
                <polyline
                  points={pathParts}
                  fill="none"
                  stroke="#D93829"
                  strokeWidth={2.5}
                  strokeDasharray="6 6"
                />
              );
            })()}
            {restaurants.map((rest) => {
              const [x, y] = toXY(rest.lat, rest.lng);
              return (
                <circle
                  key={rest.id}
                  cx={x}
                  cy={y}
                  r={7}
                  fill="#F59E0B"
                  stroke="#171717"
                  strokeWidth={2}
                >
                  <title>Restaurant {rest.id.slice(0, 6)}</title>
                </circle>
              );
            })}
            {orders
              .filter((o) => o.status !== "DELIVERED")
              .map((ord) => {
                const [x, y] = toXY(ord.delivery_lat, ord.delivery_lng);
                const active = selectedOrder?.order_id === ord.order_id;
                return (
                  <circle
                    key={ord.order_id}
                    cx={x}
                    cy={y}
                    r={active ? 6.5 : 4}
                    fill={active ? "#FEE2E2" : "#E5E5E5"}
                    stroke={active ? "#D93829" : "#525252"}
                    strokeWidth={active ? 2 : 1}
                    className="cursor-pointer"
                    onClick={() => onSelectOrder(ord.order_id)}
                  >
                    <title>
                      Order {ord.order_id.slice(0, 8)} ({ord.status})
                    </title>
                  </circle>
                );
              })}
            {riders.map((rider) => {
              const [x, y] = toXY(rider.lat, rider.lng);
              const busy = rider.active_order_count > 0;
              return (
                <circle
                  key={rider.rider_id}
                  cx={x}
                  cy={y}
                  r={busy ? 6 : 4.5}
                  fill={!rider.online ? "#A3A3A3" : busy ? "#D93829" : "#16A34A"}
                  stroke="#FFFFFF"
                  strokeWidth={1.5}
                >
                  <title>
                    Rider {rider.rider_id.slice(0, 6)} ({rider.active_order_count}/{rider.capacity})
                  </title>
                </circle>
              );
            })}
          </svg>
        </div>
      ) : (
        <div ref={containerRef} className="h-[356px] w-full" />
      )}

      <div className="flex items-center justify-between border-t border-neutral-100 bg-neutral-50 px-4 py-2 text-[11px] text-neutral-500">
        <span className="flex items-center gap-1.5">
          <Navigation className="h-3 w-3" />
          Simulated rider coordinates and Haversine-based ETAs are straight-line approximations,
          not live traffic-aware road navigation.
        </span>
        <span className="font-mono">
          {riders.length} riders • {orders.length} orders
        </span>
      </div>
    </div>
  );
}
