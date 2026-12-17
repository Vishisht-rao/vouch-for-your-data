# User study materials

We conducted a user study with four participants. Two were assigned a project in survey-based
research, and the other two were assigned a project in LLM-based evaluations. The goal was for
them to execute these projects incorporating VOUCH and comment on its usability. This folder has
the documents and projects the participants were given, unchanged.

## Survey-based research
Each participant was provided a document describing a survey they had to set up on Qualtrics:
[`survey_task.pdf`](survey_task.pdf). The document contained an overview of the survey along with
sample questions that the participants were free to use. It also instructed them to incorporate
VOUCH for Survey Data, publish the survey and fill in a few responses on their own to mimic
real-world responses, download the collected responses along with the signed receipt, and
finally check that the verification passes. Its links and tab names are the tutorial's as they
were at the time of the study.

## LLM-based evaluations
We created two different projects, one for each participant.

- [`llm_projects/movie_review_sentiment_task/`](llm_projects/movie_review_sentiment_task/) is a
  movie review sentiment classification task, where the participant had to prompt different LLMs
  to classify the sentiment of multiple movie reviews using different styles of prompts and
  observe how variations in the prompts affected the distribution of the output labels.
- [`llm_projects/arxiv_classification_task/`](llm_projects/arxiv_classification_task/) is a paper
  classification task, where the participant was given multiple papers on arXiv and asked to use
  multiple LLMs to classify each into one of four categories, using different prompting
  techniques, to observe how prompt variation affects output label distribution.

Each folder has the task description (`README.md`) and the prompts (`prompts.py`). The datasets
aren't stored here, since the movie reviews and arXiv papers belong to their authors.
[`llm_projects/download_datasets.py`](llm_projects/download_datasets.py) rebuilds both the way
they were built for the study.
```
python user_study/llm_projects/download_datasets.py
```
