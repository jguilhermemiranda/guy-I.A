import io
import os
from pathlib import Path

import ollama
from dotenv import load_dotenv
from flask import Flask, jsonify, render_template, request, send_file
from werkzeug.exceptions import RequestEntityTooLarge
from werkzeug.utils import secure_filename

from . import Guy as GuyModule
from .Guy import (
    BANCO_DIR,
    historicos,
    indexar_arquivo,
    montar_prompt_contexto,
    normalizar_temperatura,
    obter_colecao,
    opcoes_modelo,
    processar_mensagem,
    registrar_decisao_contexto,
    remover_documento,
)
from .debate import (
    CONFIGURACAO as CONFIGURACAO_DEBATE,
    DebateError,
    DebateService,
)
from .memoria import (
    adicionar_memoria,
    construir_contexto_memoria,
    criar_banco_memoria,
    editar_memoria,
    listar_memorias,
    remover_memoria,
)
from .perfil import (
    PADRAO_PREFERENCIAS,
    atualizar_perfil,
    construir_contexto_perfil,
    criar_banco_perfil,
    instrucao_preferencias,
    obter_perfil,
)
from .voz import (
    LIMITE_AMOSTRA_BYTES,
    VozIndisponivel,
    referencia_voz_disponivel,
    remover_referencia_voz,
    salvar_referencia_voz,
    sintetizar_wav,
    transcrever_wav,
)


MODELO_GUY = "joaoguilhermeomiranda/guy"
MODELO_FEARTH = "joaoguilhermeomiranda/fearth"
AGENTES_VALIDOS = {"guy", "fearth", "debate"}

# O histórico global do chat é independente das sessões estruturadas de Debate.
historicos_fearth = {}
PROJECT_DIR = Path(__file__).resolve().parent.parent
RESOURCES_DIR = PROJECT_DIR / "resources"

app = Flask(
    __name__,
    template_folder=str(RESOURCES_DIR / "templates"),
    static_folder=str(RESOURCES_DIR / "static"),
)
app.config["MAX_CONTENT_LENGTH"] = 50 * 1024 * 1024
app.config["MAX_VOICE_AUDIO_BYTES"] = 15 * 1024 * 1024
app.config["MAX_VOICE_REFERENCE_BYTES"] = LIMITE_AMOSTRA_BYTES

load_dotenv()
USUARIO = {
    "id": "single-user",
    "username": os.environ.get("GUY_USERNAME", "usuario").strip() or "usuario",
    "tipo": "USER",
}
criar_banco_memoria()
criar_banco_perfil()


def _cliente_llm_debate(modelo, mensagens):
    agente = "fearth" if "fearth" in modelo.lower() else "guy"
    resposta = ollama.chat(
        model=modelo,
        messages=mensagens,
        options=opcoes_modelo(agente),
        keep_alive="30m",
    )
    conteudo = resposta.get("message", {}).get("content", "").strip()
    if not conteudo:
        raise RuntimeError("O Ollama não retornou conteúdo para o debate.")
    return conteudo


def _pesquisar_fontes_debate(consulta, limite, timeout):
    if GuyModule.DDGS is None:
        raise RuntimeError("A biblioteca ddgs não está instalada.")
    with GuyModule.DDGS(timeout=timeout) as ddgs:
        resultados = ddgs.text(
            consulta,
            region="br-pt",
            safesearch="moderate",
            max_results=limite,
        )
        return [dict(resultado) for resultado in resultados]


DEBATE_PESQUISA_DISPONIVEL = GuyModule.DDGS is not None
debate_service = DebateService(
    llm_client=_cliente_llm_debate,
    searcher=_pesquisar_fontes_debate if DEBATE_PESQUISA_DISPONIVEL else None,
    pesquisa_disponivel=DEBATE_PESQUISA_DISPONIVEL,
)


def contexto_usuario(usuario):
    """Retorna as preferências e o contexto técnico que valem nesta resposta."""
    perfil = obter_perfil(usuario["username"])
    return perfil, construir_contexto_perfil(usuario["username"])


def resposta_ollama(modelo, mensagens, temperatura=None, agente="guy"):
    resposta = ollama.chat(
        model=modelo,
        messages=mensagens,
        options=opcoes_modelo(agente, temperatura),
        keep_alive="30m",
    )
    conteudo = resposta.get("message", {}).get("content", "").strip()
    if not conteudo:
        raise RuntimeError("O Ollama não retornou uma resposta.")
    return conteudo


def verificar_ollama():
    try:
        resposta = ollama.list()
    except Exception as erro:
        app.logger.exception("O Ollama não está acessível: %s", erro)
        return False, []
    if isinstance(resposta, dict):
        modelos = resposta.get("models", [])
    else:
        modelos = getattr(resposta, "models", [])
    nomes = []
    for modelo in modelos:
        if isinstance(modelo, dict):
            nome = str(modelo.get("name") or modelo.get("model", "")).strip()
        else:
            nome = str(
                getattr(modelo, "model", "")
                or getattr(modelo, "name", "")
            ).strip()
        if nome:
            nomes.append(nome)
    return True, nomes


def responder_fearth(
    usuario,
    mensagem,
    temperatura=None,
    contexto_habilitado=True,
):
    username = usuario["username"]
    historico = historicos_fearth.setdefault(username, [])
    try:
        perfil = obter_perfil(username)
    except Exception as erro:
        app.logger.exception("Falha ao carregar as preferências da Fearth: %s", erro)
        perfil = {"preferencias": dict(PADRAO_PREFERENCIAS)}
    try:
        contexto_perfil = (
            construir_contexto_perfil(username) if contexto_habilitado else ""
        )
    except Exception as erro:
        app.logger.exception("Falha ao carregar o perfil técnico da Fearth: %s", erro)
        contexto_perfil = "O perfil técnico não está disponível nesta mensagem."
    try:
        memoria = construir_contexto_memoria(username)
    except Exception as erro:
        app.logger.exception("Falha ao carregar a memória persistente da Fearth: %s", erro)
        memoria = "A memória persistente não está disponível nesta mensagem."
    montagem = montar_prompt_contexto(
        mensagem,
        historico,
        memoria,
        modo=contexto_habilitado,
        contexto_adicional={
            "PERFIL TÉCNICO DO USUÁRIO": contexto_perfil,
        },
    )
    registrar_decisao_contexto(app.logger, montagem, "fearth")
    sistema = {
        "role": "system",
        "content": (
            "Você é Fearth, uma agente independente, analítica e respeitosa. "
            "Não concorde automaticamente: aponte premissas frágeis, riscos e "
            "alternativas quando fizer sentido. Responda à mensagem atual "
            "delimitada; o contexto auxiliar pode não se aplicar.\n\n"
            f"{instrucao_preferencias(perfil['preferencias'])}\n\n"
        ),
    }
    mensagens = [sistema, {"role": "user", "content": montagem["prompt"]}]
    resposta = resposta_ollama(MODELO_FEARTH, mensagens, temperatura=temperatura, agente="fearth")
    historico.extend([
        {"role": "user", "content": mensagem},
        {"role": "assistant", "content": resposta},
    ])
    return resposta


@app.route("/")
@app.route("/inicio")
def inicio():
    return render_template("index.html")


@app.route("/api/status", methods=["GET"])
def api_status():
    disponivel, modelos = verificar_ollama()
    modelos_normalizados = {
        modelo.split(":")[0]
        for modelo in modelos
    }
    faltantes = [
        modelo
        for modelo in (MODELO_GUY, MODELO_FEARTH)
        if modelo not in modelos_normalizados
    ]
    return jsonify({
        "ollama_disponivel": disponivel,
        "modelos": sorted(modelos),
        "modelos_faltantes": faltantes,
        "chat_disponivel": (
            disponivel
            and MODELO_GUY in modelos_normalizados
            and MODELO_FEARTH in modelos_normalizados
        ),
    })


@app.route("/chat", methods=["POST"])
def chat():
    dados = request.get_json(silent=True)
    if not isinstance(dados, dict):
        return jsonify({"detail": "JSON inválido."}), 400

    mensagem = str(dados.get("mensagem", "")).strip()
    agente = str(dados.get("agente", "guy")).lower().strip()
    temperatura = dados.get("temperatura")
    temperatura = normalizar_temperatura(temperatura, 0.2)
    if "contexto_habilitado" in dados:
        if not isinstance(dados["contexto_habilitado"], bool):
            return jsonify({"detail": "O modo de contexto precisa ser booleano."}), 400
        contexto_habilitado = dados["contexto_habilitado"]
    else:
        contexto_habilitado = obter_perfil(USUARIO["username"])["preferencias"].get(
            "contexto_habilitado",
            True,
        )
        if not isinstance(contexto_habilitado, bool):
            app.logger.error("A preferência contexto_habilitado não é booleana.")
            return jsonify({
                "detail": (
                    "A preferência de contexto está inválida. Atualize-a em "
                    "Perfil e preferências."
                )
            }), 500
    if not mensagem:
        return jsonify({"detail": "A mensagem não pode estar vazia."}), 400
    if agente not in AGENTES_VALIDOS:
        return jsonify({"detail": "Agente inválido."}), 400

    try:
        if agente == "debate":
            return jsonify({
                "detail": (
                    "O modo Debate agora usa sessões estruturadas. "
                    "Abra a opção Debate estruturado."
                )
            }), 409
        if agente == "fearth":
            return jsonify({
                "modo": "simples",
                "agente": "fearth",
                "resposta": responder_fearth(
                    USUARIO,
                    mensagem,
                    temperatura=temperatura,
                    contexto_habilitado=contexto_habilitado,
                ),
            })

        return jsonify({
            "modo": "simples",
            "agente": "guy",
            "resposta": processar_mensagem(
                USUARIO,
                mensagem,
                temperatura=temperatura,
                contexto_habilitado=contexto_habilitado,
            ),
        })
    except Exception as erro:
        app.logger.exception("Erro no chat: %s", erro)
        disponivel, _ = verificar_ollama()
        if not disponivel:
            return jsonify({
                "detail": (
                    "O Ollama não está acessível. Reinicie o G.U.Y. ou o Ollama "
                    "e tente novamente."
                )
            }), 503
        return jsonify({"detail": f"Erro ao processar mensagem: {erro}"}), 500


@app.route("/nova-conversa", methods=["POST"])
def nova_conversa():
    username = USUARIO["username"]
    historicos[username] = []
    historicos_fearth.pop(username, None)
    return jsonify({"sucesso": True})


@app.route("/debate")
def debate():
    return render_template("debate.html")


@app.route("/api/debate", methods=["GET"])
def api_estado_debate():
    return jsonify({
        "sessao_ativa": debate_service.active(),
        "sessoes": debate_service.list_sessions(),
        "configuracao": CONFIGURACAO_DEBATE,
        "pesquisa_disponivel": DEBATE_PESQUISA_DISPONIVEL,
        "interrupcao_disponivel": False,
    })


@app.route("/api/debate", methods=["POST"])
def api_iniciar_debate():
    dados = request.get_json(silent=True)
    if not isinstance(dados, dict):
        return jsonify({"detail": "JSON inválido."}), 400
    try:
        sessao = debate_service.create(
            dados,
            idempotency_key=request.headers.get("Idempotency-Key"),
        )
    except DebateError as erro:
        return jsonify({"detail": str(erro)}), 400
    except Exception as erro:
        app.logger.exception("Não foi possível iniciar a sessão de debate: %s", erro)
        return jsonify({
            "detail": "Não foi possível salvar/iniciar a sessão de debate."
        }), 500
    return jsonify(sessao), 201


@app.route("/api/debate/<session_id>", methods=["GET"])
def api_obter_debate(session_id):
    try:
        return jsonify(debate_service.get(session_id))
    except DebateError as erro:
        return jsonify({"detail": str(erro)}), 404


@app.route("/api/debate/<session_id>/<acao>", methods=["POST"])
def api_comando_debate(session_id, acao):
    operacoes = {
        "pausar": debate_service.pause,
        "continuar": debate_service.resume,
        "interromper": debate_service.interrupt,
        "encerrar": debate_service.end_early,
        "cancelar": debate_service.cancel,
        "tentar-novamente": debate_service.resume,
        "tentar-resumo": debate_service.retry_summary,
    }
    operacao = operacoes.get(acao)
    if operacao is None:
        return jsonify({"detail": "Comando de debate desconhecido."}), 404
    try:
        return jsonify(operacao(session_id))
    except DebateError as erro:
        return jsonify({"detail": str(erro)}), 409
    except Exception as erro:
        app.logger.exception("Comando %s falhou na sessão %s: %s", acao, session_id, erro)
        return jsonify({"detail": "Não foi possível executar o comando de debate."}), 500


@app.route("/api/voz/transcrever", methods=["POST"])
def api_transcrever_voz():
    arquivo = request.files.get("audio")
    if not arquivo:
        return jsonify({"detail": "Envie um áudio para transcrever."}), 400
    audio = arquivo.read(app.config["MAX_VOICE_AUDIO_BYTES"] + 1)
    if len(audio) > app.config["MAX_VOICE_AUDIO_BYTES"]:
        return jsonify({"detail": "O áudio excede o limite de 15 MB."}), 413
    try:
        texto = transcrever_wav(audio)
    except VozIndisponivel as erro:
        return jsonify({"detail": str(erro)}), 503
    except ValueError as erro:
        return jsonify({"detail": str(erro)}), 400
    except Exception as erro:
        app.logger.exception("Erro na transcrição local: %s", erro)
        return jsonify({"detail": "Não foi possível transcrever este áudio localmente."}), 500
    if not texto:
        return jsonify({"detail": "Não foi detectada fala. Tente novamente mais perto do microfone."}), 422
    return jsonify({"texto": texto})


@app.route("/api/voz/referencia", methods=["GET"])
def api_estado_referencia_voz():
    return jsonify({"disponivel": referencia_voz_disponivel()})


@app.route("/api/voz/referencia", methods=["POST"])
def api_salvar_referencia_voz():
    arquivo = request.files.get("audio")
    if not arquivo:
        return jsonify({"detail": "Envie uma gravação para salvar."}), 400
    audio = arquivo.read(app.config["MAX_VOICE_REFERENCE_BYTES"] + 1)
    if len(audio) > app.config["MAX_VOICE_REFERENCE_BYTES"]:
        return jsonify({"detail": "A gravação excede o limite de 5 MB."}), 413
    try:
        salvar_referencia_voz(audio)
    except ValueError as erro:
        return jsonify({"detail": str(erro)}), 400
    except Exception as erro:
        app.logger.exception("Erro ao salvar a referência de voz: %s", erro)
        return jsonify({"detail": "Não foi possível salvar a amostra de voz localmente."}), 500
    return jsonify({"sucesso": True})


@app.route("/api/voz/referencia", methods=["DELETE"])
def api_remover_referencia_voz():
    try:
        remover_referencia_voz()
        atualizar_perfil(
            USUARIO["username"],
            {"preferencias": {"usar_voz_personalizada": False}},
        )
    except OSError as erro:
        app.logger.exception("Erro ao remover a referência de voz: %s", erro)
        return jsonify({"detail": "Não foi possível remover a amostra de voz."}), 500
    except Exception as erro:
        app.logger.exception("Erro ao atualizar as preferências de voz: %s", erro)
        return jsonify({
            "detail": "A amostra foi apagada, mas não foi possível atualizar as preferências."
        }), 500
    return jsonify({"sucesso": True})


@app.route("/api/voz/sintetizar", methods=["POST"])
def api_sintetizar_voz():
    dados = request.get_json(silent=True)
    if not isinstance(dados, dict):
        return jsonify({"detail": "JSON inválido."}), 400
    texto = str(dados.get("texto", "")).strip()
    idioma = str(dados.get("idioma", "pt-BR"))
    idiomas = {"pt-BR": "pt", "en-US": "en", "es-ES": "es"}
    if idioma not in idiomas:
        return jsonify({"detail": "O idioma selecionado não é compatível com a voz."}), 400
    try:
        audio = sintetizar_wav(texto, idioma=idiomas[idioma])
    except VozIndisponivel as erro:
        return jsonify({"detail": str(erro)}), 503
    except ValueError as erro:
        return jsonify({"detail": str(erro)}), 400
    except Exception as erro:
        app.logger.exception("Erro na síntese local de voz: %s", erro)
        return jsonify({"detail": "Não foi possível sintetizar a fala localmente."}), 500
    return send_file(
        io.BytesIO(audio),
        mimetype="audio/wav",
        download_name="resposta.wav",
    )


@app.route("/perfil")
def perfil():
    return render_template("perfil.html")


@app.route("/api/perfil", methods=["GET"])
def api_obter_perfil():
    return jsonify(obter_perfil(USUARIO["username"]))


@app.route("/api/perfil", methods=["PUT"])
def api_atualizar_perfil():
    dados = request.get_json(silent=True)
    if not isinstance(dados, dict):
        return jsonify({"detail": "JSON inválido."}), 400
    preferencias = dados.get("preferencias", {})
    if (
        isinstance(preferencias, dict)
        and preferencias.get("usar_voz_personalizada")
        and not referencia_voz_disponivel()
    ):
        return jsonify({
            "detail": "Grave e salve uma amostra antes de ativar a voz personalizada."
        }), 400
    try:
        return jsonify(atualizar_perfil(USUARIO["username"], dados))
    except ValueError as erro:
        return jsonify({"detail": str(erro)}), 400


@app.route("/api/conhecimento/arquivos", methods=["POST"])
def api_adicionar_arquivo_conhecimento():
    arquivo = request.files.get("arquivo")
    if not arquivo or not arquivo.filename:
        return jsonify({"detail": "Selecione um arquivo para adicionar."}), 400

    nome_arquivo = secure_filename(arquivo.filename)
    extensao = Path(nome_arquivo).suffix.lower()
    if not nome_arquivo or extensao not in {".pdf", ".txt", ".md"}:
        return jsonify({"detail": "Use um arquivo PDF, TXT ou MD."}), 400

    BANCO_DIR.mkdir(parents=True, exist_ok=True)
    caminho = BANCO_DIR / nome_arquivo
    if caminho.exists():
        return jsonify({
            "detail": "Já existe um arquivo com esse nome na base de conhecimento."
        }), 409

    arquivo.save(caminho)
    if caminho.stat().st_size == 0:
        caminho.unlink()
        return jsonify({"detail": "O arquivo selecionado está vazio."}), 400

    colecao = None
    try:
        colecao = obter_colecao()
        trechos_indexados = indexar_arquivo(
            colecao,
            caminho,
            fail_on_error=True,
        )
        if not trechos_indexados:
            caminho.unlink()
            return jsonify({
                "detail": "Não foi possível extrair conteúdo para indexar. Verifique o arquivo e tente novamente."
            }), 422
    except Exception as erro:
        if colecao is not None:
            remover_documento(colecao, caminho)
        caminho.unlink(missing_ok=True)
        app.logger.exception("Erro ao indexar arquivo de conhecimento: %s", erro)
        return jsonify({"detail": "Não foi possível adicionar o arquivo à base de conhecimento."}), 500

    return jsonify({
        "sucesso": True,
        "arquivo": nome_arquivo,
        "trechos_indexados": trechos_indexados,
    }), 201


@app.route("/api/conhecimento/arquivos", methods=["GET"])
def api_listar_arquivos_conhecimento():
    if not BANCO_DIR.exists():
        return jsonify({"arquivos": []})

    arquivos = []
    for caminho in sorted(BANCO_DIR.rglob("*")):
        if caminho.is_file() and caminho.suffix.lower() in {".pdf", ".txt", ".md"}:
            arquivos.append({
                "caminho": caminho.relative_to(BANCO_DIR).as_posix(),
                "nome": caminho.name,
                "tamanho": caminho.stat().st_size,
            })
    return jsonify({"arquivos": arquivos})


@app.route("/api/conhecimento/arquivos", methods=["DELETE"])
def api_remover_arquivo_conhecimento():
    dados = request.get_json(silent=True)
    if not isinstance(dados, dict):
        return jsonify({"detail": "JSON inválido."}), 400

    caminho_relativo = str(dados.get("caminho", "")).strip()
    if not caminho_relativo:
        return jsonify({"detail": "Selecione um arquivo para remover."}), 400

    try:
        raiz = BANCO_DIR.resolve()
        caminho = (raiz / Path(caminho_relativo)).resolve()
        caminho.relative_to(raiz)
    except (OSError, RuntimeError, ValueError):
        return jsonify({"detail": "Caminho de arquivo inválido."}), 400

    if caminho.suffix.lower() not in {".pdf", ".txt", ".md"} or not caminho.is_file():
        return jsonify({"detail": "Arquivo não encontrado na base de conhecimento."}), 404

    try:
        colecao = obter_colecao()
        remover_documento(colecao, caminho)
        caminho.unlink()
    except Exception as erro:
        app.logger.exception("Erro ao remover arquivo de conhecimento: %s", erro)
        return jsonify({"detail": "Não foi possível remover o arquivo da base de conhecimento."}), 500

    return jsonify({"sucesso": True, "arquivo": caminho.name})


@app.route("/memorias")
def memorias():
    return render_template("memorias.html")


@app.route("/api/memorias", methods=["GET"])
def api_listar_memorias():
    resultado = []
    for memoria in listar_memorias(USUARIO["username"]):
        resultado.append({
            "id": memoria[0],
            "categoria": memoria[1],
            "memoria": memoria[2],
            "importancia": memoria[3],
            "criado_em": memoria[4],
        })
    return jsonify({"memorias": resultado})


def dados_memoria():
    dados = request.get_json(silent=True)
    if not isinstance(dados, dict):
        return None, (jsonify({"detail": "JSON inválido."}), 400)

    memoria = str(dados.get("memoria", "")).strip()
    categoria = str(dados.get("categoria", "geral")).strip()
    if not memoria:
        return None, (jsonify({"detail": "A memória não pode estar vazia."}), 400)

    try:
        importancia = int(dados.get("importancia", 1))
    except (TypeError, ValueError):
        importancia = 1
    return (memoria, categoria, max(1, min(importancia, 5))), None


@app.route("/api/memorias", methods=["POST"])
def api_adicionar_memoria():
    valores, erro = dados_memoria()
    if erro:
        return erro
    memoria, categoria, importancia = valores
    adicionada = adicionar_memoria(USUARIO["username"], memoria, categoria, importancia)
    return jsonify({"sucesso": True, "adicionada": adicionada})


@app.route("/api/memorias/<int:memoria_id>", methods=["PUT"])
def api_editar_memoria(memoria_id):
    valores, erro = dados_memoria()
    if erro:
        return erro
    memoria, categoria, importancia = valores
    alterada = editar_memoria(USUARIO["username"], memoria_id, memoria, categoria, importancia)
    if not alterada:
        return jsonify({"detail": "Memória não encontrada."}), 404
    return jsonify({"sucesso": True})


@app.route("/api/memorias/<int:memoria_id>", methods=["DELETE"])
def api_remover_memoria(memoria_id):
    removida = remover_memoria(USUARIO["username"], memoria_id)
    if not removida:
        return jsonify({"detail": "Memória não encontrada."}), 404
    return jsonify({"sucesso": True})


@app.errorhandler(RequestEntityTooLarge)
def arquivo_grande_demais(_erro):
    return jsonify({"detail": "O arquivo excede o limite de 50 MB."}), 413


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=False)
