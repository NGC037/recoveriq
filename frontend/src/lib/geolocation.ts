export interface GpsReading {
  latitude: number | null;
  longitude: number | null;
  accuracy_meters: number | null;
  gps_status: "VERIFIED" | "APPROXIMATE" | "UNVERIFIED";
}

export function captureDeviceLocation(): Promise<GpsReading> {
  return new Promise((resolve) => {
    if (typeof window === "undefined" || !("geolocation" in navigator)) {
      resolve({
        latitude: null,
        longitude: null,
        accuracy_meters: null,
        gps_status: "UNVERIFIED",
      });
      return;
    }

    navigator.geolocation.getCurrentPosition(
      (pos) => {
        const acc = Math.round(pos.coords.accuracy);
        resolve({
          latitude: Number(pos.coords.latitude.toFixed(6)),
          longitude: Number(pos.coords.longitude.toFixed(6)),
          accuracy_meters: acc,
          gps_status: acc <= 50 ? "VERIFIED" : "APPROXIMATE",
        });
      },
      () => {
        resolve({
          latitude: null,
          longitude: null,
          accuracy_meters: null,
          gps_status: "UNVERIFIED",
        });
      },
      { enableHighAccuracy: true, timeout: 8000, maximumAge: 0 },
    );
  });
}
