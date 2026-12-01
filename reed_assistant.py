"""Lightweight French NLP retrieval for the public REED assistant.

The answers are deliberately limited to the curated information below. This
keeps the assistant useful without inventing administrative or historical facts.
"""
import re
import unicodedata

STOP_WORDS = {
    'a', 'ai', 'au', 'aux', 'avec', 'ce', 'ces', 'comment', 'dans', 'de', 'des',
    'du', 'en', 'est', 'et', 'je', 'la', 'le', 'les', 'ma', 'mes', 'mon', 'pour',
    'que', 'qui', 'sur', 'un', 'une', 'vous', 'votre', 'svp', 'sil', 'plait'
}

KNOWLEDGE = [
    {
        'topics': 'bonjour salut bonsoir coucou hello hey',
        'answer': "Bonjour ! Je suis Reedy, le compagnon virtuel du REED. Comment puis-je vous aider aujourd’hui ?"
    },
    {
        'topics': 'qui es tu qui etes vous presente nom reedy assistant',
        'answer': "Je suis Reedy, l’assistant virtuel du Rassemblement des Élèves et Étudiants de Diamniadio (REED). Je vous aide à trouver rapidement les informations utiles sur la plateforme."
    },
    {
        'topics': 'aide aider peux tu faire comment peux tu aider aide moi capacite services',
        'answer': "Je peux vous aider avec les demandes de logement et de bourse, les documents à fournir, la liste des admis, les contacts du REED, son histoire, ses valeurs et ses présidents. Posez votre question avec vos propres mots."
    },
    {
        'topics': 'logement demande procedure formulaire pieces documents certificat inscription residence manuscrite cni carte membre',
        'answer': "Pour une demande de logement, attendez l’ouverture des demandes, remplissez le formulaire en ligne, joignez les pièces demandées puis soumettez votre dossier. Les pièces indiquées sont notamment le certificat d’inscription, le certificat de résidence, la demande manuscrite, la carte de membre REED et la CNI."
    },
    {
        'topics': 'nouveau bachelier niveau etude licence l1 l2 l3 master m1 m2 logement',
        'answer': "Dans le formulaire logement, sélectionnez « nouveau bachelier » si c’est votre situation. Sinon, choisissez votre niveau d’étude : L1, L2, L3, M1 ou M2."
    },
    {
        'topics': 'bourse demande procedure etudiant pieces certificat inscription cni residence carte membre manuscrite',
        'answer': "Pour une demande de bourse étudiant, remplissez le formulaire lorsque la campagne est ouverte et joignez la demande manuscrite, le certificat d’inscription ou carte étudiant, la CNI, le certificat de résidence et la carte de membre REED."
    },
    {
        'topics': 'bourse eleve bulletin s2 certificat scolarite pieces document',
        'answer': "Pour une demande de bourse élève, les documents demandés comprennent la demande manuscrite, le certificat de scolarité, le bulletin S2, le certificat de résidence et la carte de membre REED."
    },
    {
        'topics': 'admis liste resultat approuve logement appartement chambre',
        'answer': "La liste des admis au logement est mise à jour par l’administration après approbation des dossiers. Elle indique le nom, l’appartement et la chambre lorsque l’attribution a été renseignée."
    },
    {
        'topics': 'histoire reed fondation magistere presidents president arona moustapha alassane adama mamadou ousmane moussa thione ibrahima',
        'answer': "Le REED s’est construit autour de l’unité, de l’entraide et de la réussite collective. Son histoire comprend la fondation, les luttes pour les droits étudiants, l’institutionnalisation, la modernisation et le rayonnement actuel. La page « Histoire du REED » présente la chronologie et les présidents."
    },
    {
        'topics': 'president actuel ibrahima sene magistere 11',
        'answer': "Le président présenté pour le Magistère 11, le magistère actuel, est Ibrahima Sene. Retrouvez l’ensemble des présidences sur la page « Histoire du REED »."
    },
    {
        'topics': 'contact contacter telephone email adresse diamniadio joindre responsable reed whatsapp',
        'answer': "Vous pouvez joindre le REED par e-mail à reeddiamniadio@gmail.com ou commissionsociale.reed@gmail.com. Les contacts affichés sont : SG +221 78 142 83 19 et PCS-E +221 77 396 10 04. Le REED est basé à Diamniadio, Sénégal."
    },
    {
        'topics': 'fondateur fondation date creation 2001 debut reed',
        'answer': "Le REED a été fondé en 2001 à Diamniadio pour fédérer les élèves et étudiants autour de l’unité, de l’entraide et de la réussite collective."
    },
    {
        'topics': 'arona ngom president magistere 1 4',
        'answer': "Arona Ngom est présenté comme président des Magistères 1 et 4 du REED."
    },
    {
        'topics': 'moustapha sambou elhadji president magistere 2',
        'answer': "Moustapha Sambou (Elhadji) est présenté comme président du Magistère 2 du REED."
    },
    {
        'topics': 'alassane diaw president magistere 3',
        'answer': "Alassane Diaw est présenté comme président du Magistère 3 du REED."
    },
    {
        'topics': 'adama mohamed mbaye president magistere 5',
        'answer': "Adama Mohamed Mbaye est présenté comme président du Magistère 5 du REED."
    },
    {
        'topics': 'mamadou gueye president magistere 6',
        'answer': "Mamadou Gueye est présenté comme président du Magistère 6 du REED."
    },
    {
        'topics': 'ousmane sow president magistere 7',
        'answer': "Ousmane Sow est présenté comme président du Magistère 7 du REED."
    },
    {
        'topics': 'mamadou lamarana diallo president magistere 8',
        'answer': "Mamadou Lamarana Diallo est présenté comme président du Magistère 8 du REED."
    },
    {
        'topics': 'moussa dabo president magistere 9',
        'answer': "Moussa Dabo est présenté comme président du Magistère 9 du REED."
    },
    {
        'topics': 'thione ngom president magistere 10',
        'answer': "Thione Ngom est présenté comme président du Magistère 10 du REED."
    },
    {
        'topics': 'valeurs unite engagement excellence resilience innovation rayonnement mission',
        'answer': "Les valeurs mises en avant par le REED sont l’unité, l’engagement, l’excellence, la résilience, l’innovation et le rayonnement. Sa mission est de défendre les intérêts des élèves et étudiants de Diamniadio et d’améliorer leurs conditions de vie."
    },
]

SYNONYMS = {
    'dossier': 'demande', 'papier': 'document', 'papiers': 'document',
    'loger': 'logement', 'chambre': 'logement', 'aide': 'bourse',
    'historique': 'histoire', 'presidence': 'president', 'resultats': 'admis',
    'premier': '1', 'premiere': '1', '1er': '1', '1ere': '1',
    'deuxieme': '2', 'second': '2', 'seconde': '2', '2e': '2',
    'troisieme': '3', '3e': '3', 'quatrieme': '4', '4e': '4',
    'cinquieme': '5', '5e': '5', 'sixieme': '6', '6e': '6',
    'septieme': '7', '7e': '7', 'huitieme': '8', '8e': '8',
    'neuvieme': '9', '9e': '9', 'dixieme': '10', '10e': '10',
    'onzieme': '11', '11e': '11'
}

def normalize(text):
    text = unicodedata.normalize('NFKD', text.lower())
    text = ''.join(char for char in text if not unicodedata.combining(char))
    tokens = re.findall(r"[a-z0-9]+", text)
    return {SYNONYMS.get(token, token) for token in tokens if token not in STOP_WORDS}

def answer_question(question):
    tokens = normalize(question)
    if not tokens:
        return {
            'answer': "Écrivez votre question, par exemple : « Quels documents faut-il pour la bourse ? »",
            'confidence': 'low'
        }

    ranked = []
    for entry in KNOWLEDGE:
        topics = normalize(entry['topics'])
        score = len(tokens & topics)
        ranked.append((score, entry))
    score, best = max(ranked, key=lambda item: item[0])

    if score == 0:
        return {
            'answer': "Je peux répondre sur les demandes de logement, les bourses, les pièces à fournir, la liste des admis et l’histoire du REED. Reformulez votre question avec ces mots-clés.",
            'confidence': 'low'
        }
    return {'answer': best['answer'], 'confidence': 'high' if score > 1 else 'medium'}
