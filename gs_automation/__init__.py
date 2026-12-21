"""gs_automation — capa local de automatización segura de Golden Stack.

Diseño de seguridad:
  * fail-closed: cualquier duda de saldo, configuración o estado aborta.
  * sin efectos por defecto: el CLI es check-only salvo flag explícito.
  * no toca el Sheet ni desactiva AIO; no introduce cambios de esquema.
  * conserva códigos estructurados de DataForSEO (top-level y task).
"""

__all__ = ["errors"]
__version__ = "0.1.0"
