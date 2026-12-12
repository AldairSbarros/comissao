"use client";

import { useEffect, useRef, useState } from "react";
import { Crop, RotateCw, X } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogHeader, DialogTitle } from "@/components/ui/dialog";

interface CropArea {
  x: number;
  y: number;
  width: number;
  height: number;
}

interface ImageCropModalProps {
  open: boolean;
  imageUrl: string;
  onClose: () => void;
  onCrop: (croppedImageUrl: string) => void;
}

export function ImageCropModal({ open, imageUrl, onClose, onCrop }: ImageCropModalProps) {
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const [cropArea, setCropArea] = useState<CropArea | null>(null);
  const [rotation, setRotation] = useState(0);
  const [isDragging, setIsDragging] = useState(false);
  const [startPos, setStartPos] = useState({ x: 0, y: 0 });
  const [imageSize, setImageSize] = useState({ width: 0, height: 0, displayWidth: 0, displayHeight: 0 });
  const [imageLoaded, setImageLoaded] = useState(false);

  useEffect(() => {
    if (!open || !imageUrl) return;

    setImageLoaded(false);
    setCropArea(null);
    setRotation(0);

    const img = new Image();
    img.crossOrigin = "anonymous";
    img.onload = () => {
      const maxWidth = Math.min(window.innerWidth - 100, 900);
      const maxHeight = window.innerHeight - 250;
      let displayWidth = img.naturalWidth;
      let displayHeight = img.naturalHeight;

      if (displayWidth > maxWidth) {
        displayHeight = (displayHeight * maxWidth) / displayWidth;
        displayWidth = maxWidth;
      }
      if (displayHeight > maxHeight) {
        const ratio = maxHeight / displayHeight;
        displayWidth *= ratio;
        displayHeight = maxHeight;
      }

      setImageSize({
        width: img.naturalWidth,
        height: img.naturalHeight,
        displayWidth,
        displayHeight,
      });
      setImageLoaded(true);
    };
    img.src = imageUrl;
  }, [open, imageUrl]);

  function handleMouseDown(e: React.MouseEvent<HTMLDivElement>) {
    if (!imageLoaded) return;
    setIsDragging(true);
    const rect = e.currentTarget.getBoundingClientRect();
    setStartPos({ x: e.clientX - rect.left, y: e.clientY - rect.top });
    setCropArea({ x: e.clientX - rect.left, y: e.clientY - rect.top, width: 0, height: 0 });
  }

  function handleMouseMove(e: React.MouseEvent<HTMLDivElement>) {
    if (!isDragging || !startPos) return;
    const rect = e.currentTarget.getBoundingClientRect();
    const currentX = Math.max(0, Math.min(e.clientX - rect.left, imageSize.displayWidth));
    const currentY = Math.max(0, Math.min(e.clientY - rect.top, imageSize.displayHeight));

    setCropArea({
      x: Math.min(startPos.x, currentX),
      y: Math.min(startPos.y, currentY),
      width: Math.abs(currentX - startPos.x),
      height: Math.abs(currentY - startPos.y),
    });
  }

  function handleMouseUp() {
    setIsDragging(false);
  }

  function handleRotate() {
    setRotation((prev) => (prev + 90) % 360);
    setCropArea(null);
  }

  async function handleApplyCrop() {
    if (!cropArea || !canvasRef.current || !imageLoaded) return;

    const canvas = canvasRef.current;
    const ctx = canvas.getContext("2d");
    if (!ctx) return;

    const scaleX = imageSize.width / imageSize.displayWidth;
    const scaleY = imageSize.height / imageSize.displayHeight;

    const img = new Image();
    img.crossOrigin = "anonymous";
    img.src = imageUrl;

    await new Promise((resolve) => {
      img.onload = resolve;
    });

    const tempCanvas = document.createElement("canvas");
    tempCanvas.width = imageSize.width;
    tempCanvas.height = imageSize.height;
    const tempCtx = tempCanvas.getContext("2d");
    if (!tempCtx) return;

    tempCtx.translate(tempCanvas.width / 2, tempCanvas.height / 2);
    tempCtx.rotate((rotation * Math.PI) / 180);
    tempCtx.drawImage(img, -imageSize.width / 2, -imageSize.height / 2);

    let finalCanvas = tempCanvas;
    if (rotation === 90 || rotation === 270) {
      finalCanvas = document.createElement("canvas");
      finalCanvas.width = imageSize.height;
      finalCanvas.height = imageSize.width;
      const finalCtx = finalCanvas.getContext("2d");
      if (finalCtx) {
        finalCtx.drawImage(tempCanvas, 0, 0);
      }
    }

    canvas.width = cropArea.width * scaleX;
    canvas.height = cropArea.height * scaleY;
    ctx.drawImage(
      finalCanvas,
      cropArea.x * scaleX,
      cropArea.y * scaleY,
      cropArea.width * scaleX,
      cropArea.height * scaleY,
      0,
      0,
      canvas.width,
      canvas.height
    );

    const croppedUrl = canvas.toDataURL("image/png");
    onCrop(croppedUrl);
    onClose();
  }

  return (
    <Dialog open={open} onOpenChange={(isOpen) => !isOpen && onClose()}>
      <DialogContent className="max-w-[95vw] max-h-[95vh] overflow-auto sm:max-w-[900px]">
        <DialogHeader>
          <DialogTitle>Selecionar área do recibo</DialogTitle>
        </DialogHeader>
        <p className="text-xs text-muted-foreground">
          Arraste para selecionar a área que deseja fazer OCR. Use o botão de rotação se necessário.
        </p>

        <div className="flex flex-col items-center gap-4 py-4">
          {imageLoaded && (
            <div
              className="relative border-2 border-dashed border-primary/30 cursor-crosshair"
              style={{
                width: imageSize.displayWidth,
                height: imageSize.displayHeight,
                minWidth: "100%",
                display: "flex",
                alignItems: "center",
                justifyContent: "center",
                backgroundImage: `url(${imageUrl})`,
                backgroundSize: "contain",
                backgroundRepeat: "no-repeat",
                backgroundPosition: "center",
                transform: `rotate(${rotation}deg)`,
              }}
              onMouseDown={handleMouseDown}
              onMouseMove={handleMouseMove}
              onMouseUp={handleMouseUp}
              onMouseLeave={handleMouseUp}
            >
              {cropArea && (
                <div
                  className="absolute border-2 border-primary bg-primary/20"
                  style={{
                    left: cropArea.x,
                    top: cropArea.y,
                    width: cropArea.width,
                    height: cropArea.height,
                  }}
                />
              )}
            </div>
          )}

          <div className="flex gap-2 w-full max-w-md">
            <Button type="button" variant="outline" onClick={handleRotate} disabled={!imageLoaded}>
              <RotateCw className="h-4 w-4 mr-2" />
              Girar
            </Button>
            <Button
              type="button"
              onClick={handleApplyCrop}
              disabled={!cropArea || !imageLoaded}
              className="flex-1"
            >
              <Crop className="h-4 w-4 mr-2" />
              Aplicar recorte
            </Button>
            <Button type="button" variant="outline" onClick={onClose}>
              Cancelar
            </Button>
          </div>

          {cropArea && (
            <div className="text-xs text-muted-foreground">
              Área selecionada: {Math.round(cropArea.width)} × {Math.round(cropArea.height)}px
            </div>
          )}
        </div>

        <canvas ref={canvasRef} className="hidden" />
      </DialogContent>
    </Dialog>
  );
}
