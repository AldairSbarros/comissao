"use client";
import { useEffect, useState } from "react";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { getPainelEntregas } from "@/lib/api";
import type { EntregaCongregacao } from "@/lib/types";

// Painel da prestacao de contas: por congregacao, quem ja entregou os
// recibos do mes e quem falta (com alerta perto do prazo).
export default function PainelEntregas() {
  const [linhas, setLinhas] = useState<EntregaCongregacao[]>([]);
  const [mes, setMes] = useState(() => {
    const d = new Date();
    return `${d.getFullYear()}/${String(d.getMonth() + 1).padStart(2, "0")}`;
  });
  useEffect(() => {
    getPainelEntregas(mes).then((r) => setLinhas(r.congregacoes)).catch(() => setLinhas([]));
  }, [mes]);
  if (linhas.length === 0) return null;
  return (
    <Card>
      <CardHeader>
        <CardTitle className="flex items-center justify-between">
          Entrega de recibos — prestação de contas
          <input type="month" className="text-sm font-normal" value={mes.replace("/", "-")}
            onChange={(e) => e.target.value && setMes(e.target.value.replace("-", "/"))} />
        </CardTitle>
      </CardHeader>
      <CardContent>
        <ul className="space-y-1 text-sm">
          {linhas.map((l) => (
            <li key={l.congregacao_id} className="flex flex-wrap items-center gap-2">
              <span className={l.entregou ? "text-emerald-500" : l.alerta_prazo ? "text-red-500" : "text-amber-500"}>
                {l.entregou ? "● entregou" : l.alerta_prazo ? "● FALTA — prazo perto/vencido" : "● ainda não entregou"}
              </span>
              <strong>{l.congregacao_nome}</strong>
              <span className="text-muted-foreground">
                {l.ocr_prontos_para_conferencia} prontos p/ conferência · {l.recibos_pendentes} pendentes · {l.recibos_confirmados} confirmados
              </span>
            </li>
          ))}
        </ul>
      </CardContent>
    </Card>
  );
}
