import { useEffect, useState } from 'react';

const API = import.meta.env.VITE_API_URL || '';

export const AVISO_SOLO_LECTURA = 'Solo comparación: TablasK ya no escribe aquí. Los cambios se hacen desde el visor de Kino.';

/** Qué está en solo lectura. Hasta que responde el servidor se asume todo bloqueado. */
export function useSoloLectura() {
  const [modo, setModo] = useState({ maestra: true, shopify: true });
  useEffect(() => {
    fetch(`${API}/api/actualizar/solo-lectura`)
      .then(r => (r.ok ? r.json() : null))
      .then(d => { if (d) setModo(d); })
      .catch(() => {});
  }, []);
  return modo;
}
