import os
import json
from fastapi import FastAPI, HTTPException, Depends, Security
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from pydantic import BaseModel
from typing import Optional
from dotenv import load_dotenv
from jose import jwt, jwk

# Importa as funções que criamos nos outros arquivos
from app.engine.retriever import get_staff_retriever, get_missing_staff_data
from app.engine.chain import get_justification_chain

# Carrega as variáveis (SEARCH_ENDPOINT, OPENAI_KEY, etc.)
load_dotenv()

# --- Configurações de Segurança ---
# Use as mesmas variáveis que você configurou no Render/Secrets do AKS
SUPABASE_JWK_PUBLIC_KEY = os.getenv("SUPABASE_JWK_PUBLIC_KEY") 
ALGORITHM = "ES256"

app = FastAPI(title="Azure Smart Staffing RAG - Produção")
security = HTTPBearer()

# --- MIDDLEWARE ROBUSTO (VALIDAÇÃO DE ASSINATURA ES256) ---
async def get_tenant_id(res: HTTPAuthorizationCredentials = Security(security)):
    """ 
    Valida a assinatura matemática do token Supabase e extrai o tenant_id.
    Este é o único método seguro para produção.
    """
    token = res.credentials
    try:
        # 1. Reconstrói a chave pública ES256
        key_data = json.loads(SUPABASE_JWK_PUBLIC_KEY)
        public_key = jwk.construct(key_data, algorithm=ALGORITHM)

        # 2. Valida assinatura e decodifica (Proteção contra falsificação)
        payload = jwt.decode(
            token, 
            public_key, 
            algorithms=[ALGORITHM], 
            options={"verify_aud": False} 
        )
        
        # 3. Extrai o tenant_id do metadado do usuário
        tenant_id = payload.get("user_metadata", {}).get("tenant_id")
        if not tenant_id:
            raise HTTPException(status_code=401, detail="Token válido, mas sem tenant_id")
            
        return tenant_id
    except Exception as e:
        print(f"DEBUG AUTH: Erro detectado -> {type(e).__name__}: {str(e)}")
        raise HTTPException(status_code=401, detail=f"Acesso Negado: Token Inválido ou Expirado")

@app.get("/health")
async def health_check():
    """Verifica se a API está online para o Liveness/Readiness Probe do AKS"""
    return {
        "status": "healthy",
        "service": "smart-staffing-api",
        "version": "1.0.0"
    }

# DEFINIÇÃO DO SCHEMA (O segredo do erro 422/500 está aqui)
class ReplacementRequest(BaseModel):
    nome: str  # Nome do vigilante ausente
    perfil_extra: Optional[str] = "Vigilante padrão para posto bancário"

@app.post("/v1/find-replacement")
async def find_replacement(
    request: ReplacementRequest, 
    tenant_id: str = Depends(get_tenant_id)
):
    # 1. Identifica quem é o colaborador ausente
    alvo = request.nome
    print(f"Iniciando busca de substituto para: {alvo}")

    # 2. Busca os dados geográficos e técnicos do faltante no Azure
    faltante_data = get_missing_staff_data(alvo, tenant_id)
    
    if not faltante_data:
        raise HTTPException(status_code=404, detail=f"Vigilante '{alvo}' não encontrado no banco de dados.")
    
    alvo_real = faltante_data.get("nome_completo")

    # 3. Extrai as coordenadas do "vigilante" para buscar vizinhos
    pos = faltante_data.get("posicao_geografica")
    if not pos or "coordinates" not in pos:
        raise HTTPException(status_code=400, detail="Colaborador sem coordenadas GPS válidas.")
    
    lon, lat = pos["coordinates"]

    # 4. Busca candidatos num raio de 30km da casa/posto do faltante
    # A query combina o que o faltante já fazia com o que você pediu a mais
    query_tecnica = f"{faltante_data.get('certificacoes')} {request.perfil_extra}"
    candidatos = get_staff_retriever(lat, lon, query_tecnica, tenant_id, max_dist_km=30)

    # 5. Limpeza: remove o próprio faltante da lista de sugestões
    candidatos_filtrados = [c for c in candidatos if c.metadata['nome_completo'] != alvo]

    if not candidatos_filtrados:
        return {
            "faltante": alvo,
            "mensagem": "Busca concluída: nenhum substituto qualificado num raio de 30km."
        }

    # 6. O CÉREBRO: A IA analisa a lista e escreve a justificativa real
    print(f"Enviando {len(candidatos_filtrados)} candidatos para análise da IA...")
    analise_final = get_justification_chain(
        alvo_real,
        request.perfil_extra, 
        candidatos_filtrados
    )

    # 7. RETORNO FINAL
    return {
        "status": "Processado com Sucesso",
        "faltante": alvo_real,
        "decisao_do_coordenador_ia": analise_final,
        "ranking_proximidade": [c.metadata['nome_completo'] for c in candidatos_filtrados]
    }