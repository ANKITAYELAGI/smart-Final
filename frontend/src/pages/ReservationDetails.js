import React, { useEffect, useState } from "react";
import { useParams, useNavigate } from "react-router-dom";
import { MapPin, Clock, CreditCard } from "lucide-react";

const ReservationDetails = () => {
  const { id } = useParams();
  const navigate = useNavigate();

  const [reservation, setReservation] = useState({});

  useEffect(() => {
    const saved = localStorage.getItem("last_reservation");
    if (saved) {
      try {
        setReservation(JSON.parse(saved));
      } catch (e) {
        console.error("Failed to parse reservation:", e);
      }
    }
  }, []);

  // Safe extraction of lotId
  const lotId = reservation?.lot_id || reservation?.lotId || reservation?.lot;
  try {
    localStorage.setItem("last_lot_page", lotId || "");
  } catch {}

  return (
    <div className="min-h-screen bg-gray-50 flex flex-col items-center justify-center px-4">
      <div className="card max-w-md w-full p-6 shadow-lg bg-white rounded-xl">

        {/* BACK BUTTON - FIXED */}
      <button
  onClick={() => {
    // Save timestamp only (optional)
    const dash = localStorage.getItem("dashboard_state");
    if (dash) {
      const updated = JSON.parse(dash);
      updated.timestamp = Date.now();
      localStorage.setItem("dashboard_state", JSON.stringify(updated));
    }

    // Tell dashboard we are returning from reservation
    sessionStorage.setItem("return_from_reservation", "yes");

    // 🔥 IMPORTANT: Prevent dashboard from overwriting the UI snapshot
    sessionStorage.setItem("freeze_dashboard_save", "yes");

    navigate("/dashboard");
  }}
  className="text-blue-600 mb-3 hover:underline"
>
  ← Back to Dashboard
</button>



        <h2 className="text-2xl font-bold mb-4 text-gray-900">
          Reservation Details
        </h2>

        <div className="space-y-3 text-gray-700">

          <p>
            <MapPin className="inline h-4 w-4 mr-1" />
            <strong>Lot:</strong> {reservation.lot_name || "Not available"}
          </p>

          <p>
            <Clock className="inline h-4 w-4 mr-1" />
            <strong>Slot:</strong> {reservation.slot_id || "Pending assignment"}
          </p>

          <p>
            <CreditCard className="inline h-4 w-4 mr-1" />
            <strong>Cost:</strong> ₹{(reservation.cost || 30).toFixed(2)}
          </p>

          <p>
            <strong>Status:</strong>{" "}
            <span
              className={
                reservation.status === "accepted"
                  ? "text-green-600 font-semibold"
                  : "text-orange-500 font-semibold"
              }
            >
              {reservation.status || "pending"}
            </span>
          </p>

          {reservation.status === "pending" && (
            <p className="text-sm text-purple-600 bg-purple-50 p-2 rounded-lg">
              ⏳ Your reservation is in <strong>pending</strong> state.<br />
              It is being evaluated using the <strong>Competition Algorithm</strong>.
            </p>
          )}

          <div className="mt-4 border-t pt-3 text-sm text-gray-500">
            Reservation ID: {id}
          </div>
        </div>

        {/* CANCEL */}
        <button
          type="button"
          onClick={async () => {
            const token = localStorage.getItem("access_token");
            const cancelUrl = `http://127.0.0.1:8000/api/reservation/cancel/${id}`;

            if (!window.confirm("Cancel reservation?")) return;

            try {
              const res = await fetch(cancelUrl, {
                method: "POST",
                headers: {
                  "Content-Type": "application/json",
                  Authorization: token ? `Bearer ${token}` : "",
                },
              });

              if (!res.ok) {
                const body = await res.json().catch(() => ({}));
                alert("Cancel failed: " + (body.detail || res.status));
                return;
              }

              alert("Reservation cancelled successfully!");

              // ensure dashboard restores state properly
              sessionStorage.setItem("return_from_reservation", "yes");
sessionStorage.setItem("freeze_dashboard_save", "yes");
navigate("/dashboard");

            } catch (err) {
              alert("Error: " + err.message);
            }
          }}
          className="mt-6 w-full bg-red-600 text-white py-2 rounded-lg"
        >
          Cancel Reservation
        </button>

        {/* MAP DIRECTIONS */}
        <button
          type="button"
          onClick={() => {
            if (!reservation.lot_lat || !reservation.lot_lng) {
              alert("Parking location missing!");
              return;
            }
            const maps = `https://www.google.com/maps/dir/?api=1&destination=${reservation.lot_lat},${reservation.lot_lng}`;
            window.open(maps, "_blank");
          }}
          className="mt-4 w-full bg-blue-600 text-white py-2 rounded-lg hover:bg-blue-700 transition"
        >
          Get Directions 🚗
        </button>
      </div>
    </div>
  );
};

export default ReservationDetails;
